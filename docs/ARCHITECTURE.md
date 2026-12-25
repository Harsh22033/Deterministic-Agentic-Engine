# System Architecture

## Overview

The Deterministic Agentic Engine is an LLM-minimal hybrid execution framework organized into five layers:

1. **Authentication & Principal Derivation** (`industrial/api.py`) — verifies HTTP API keys in constant time and derives an immutable `Role` principal strictly from server-side credentials (never request bodies).
2. **Interpretation & Independent Semantic Validation** (`industrial/routing.py`, `industrial/business_query.py`) — maps supported requests into typed intents/IR and independently extracts semantic obligations (entities, `(function, field)` aggregations, grouping dimensions, exclusions, negations, date bounds, proper-name spans, unresolved predicates).
3. **Hybrid Planning & DAG Execution** (`industrial/planning/plan.py`, `industrial/planning/execution.py`, `industrial/planning/local.py`) — runs complete deterministic plans directly; invokes the pinned loopback `llama.cpp` server only when deterministic interpretation is incomplete or unfamiliar; validates every plan before dispatch.
4. **Transactional Workflow Engine** (`industrial/workflows.py`, `industrial/approval.py`, `industrial/commands.py`) — routes all state changes through fixed Apache Hamilton workflows requiring preview, independent `APPROVAL_SIGNING_SECRET` token binding, idempotency, locking, atomic commit, and post-commit verification.
5. **Grounded Response Engine** (`industrial/response_renderer.py`, `industrial/email_automation.py`) — deterministically renders chat answers and simulated email drafts from verified evidence with factual coverage checks.

## Component Dependency Boundaries

```mermaid
flowchart LR
    CORE["engine_core/ (863 LOC, 0 domain deps)"]
    LIB["reference_domains/library/ (314 LOC)"]
    BRIDGE["industrial/core_adapter.py"]
    REL["industrial/relational_query.py"]
    APP["industrial/approval.py (0 internal deps)"]
    GRAPH["industrial/planning/graph.py (0 internal deps)"]
    IND["industrial/* (primary domain)"]

    LIB --> CORE
    BRIDGE --> CORE
    REL --> BRIDGE
    IND --> APP
    IND --> GRAPH
```

- `engine_core/` has **zero** imports from `industrial.*` or `reference_domains.*` (enforced by AST tests in `tests/test_phase11_m6_portability.py`).
- `industrial/relational_query.py:shortest_join_path()` delegates to `engine_core.relational.shortest_join_path(..., directed=True)` with 144/144 entity-pair parity.
- Production DAG scheduling (`industrial/planning/execution.py`), DB-backed tool dispatch/idempotency (`industrial/registry.py`), and industrial NL routing (`industrial/routing.py`) remain intentionally inside `industrial/`.

## Known Architectural Coupling

AST analysis across all 39 modules under `industrial/` identifies 16 circular import cycles centered on `business_query`, `domain_catalog`, `named_reads`, `planning.plan`, `relational_query`, and `routing`. The largest coupling hotspot is `industrial/routing.py` (2,583 LOC, 254 regex calls). See [DOMAIN_ADAPTERS.md](DOMAIN_ADAPTERS.md) and [LIMITATIONS.md](LIMITATIONS.md).
