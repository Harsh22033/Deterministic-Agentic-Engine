# System Architecture

Deterministic Agentic Engine separates probabilistic language interpretation from deterministic execution, validation, planning, and state mutation.

## Architectural Layers

1. **Authentication & Principal Derivation (`industrial/api.py`):** Verifies service API keys in constant time and constructs immutable `Role` principals strictly from server-side credentials.
2. **Interpretation & Semantic Validation (`industrial/routing.py`, `industrial/business_query.py`):** Converts supported requests into typed IR (`BusinessQuery` / `RelationalQuery`) and independently extracts semantic obligations (entities, `(function, field)` aggregations, grouping dimensions, negations, exclusions, date bounds, proper-name spans, and unconsumed predicates).
3. **Hybrid Planning & DAG Execution (`industrial/planning/plan.py`, `industrial/planning/execution.py`, `industrial/planning/local.py`):** Dispatches complete deterministic plans directly; invokes the local planner (`LOCAL_PLANNER_URL`) for incomplete or unfamiliar read requests; validates all plans before execution.
4. **Transactional Workflow Engine (`industrial/workflows.py`, `industrial/approval.py`, `industrial/commands.py`):** Executes all state changes exclusively through fixed Apache Hamilton workflows with read-only preview, independent HMAC-SHA256 approval tokens, optimistic versioning, idempotency, atomic commit, and post-commit verification.
5. **Grounded Response Engine (`industrial/response_renderer.py`, `industrial/email_automation.py`):** Deterministically renders chat responses and email drafts from verified evidence with factual coverage verification.

## End-to-End Execution & Authorization Boundaries

```mermaid
flowchart TD
    subgraph Client["Untrusted Caller Boundary"]
        U["Chat / Simulated Email Input"]
    end

    subgraph Auth["Trust Boundary: Auth & Scope"]
        API["FastAPI Auth (X-API-Key)"]
        EM["Email Ownership Guard"]
    end

    subgraph Read["Read-Only Execution Plane"]
        INT["Deterministic Interpreter"]
        IR["BusinessQuery / RelationalQuery IR"]
        VAL["Independent Semantic Gate"]
        LLM["Local Qwen Planner (Read-Only)"]
        COMP["Parameterized SQLAlchemy Compiler"]
        DAG["Bounded Parallel DAG Scheduler"]
    end

    subgraph Write["Controlled Mutation Plane"]
        HAM["Hamilton Workflows (Preview)"]
        TOK["HMAC Approval (APPROVAL_SIGNING_SECRET)"]
        TX["Atomic Locked Commit + Verify"]
    end

    U --> API
    API --> EM
    API --> INT
    EM --> INT
    INT --> IR
    IR --> VAL
    VAL -- "Complete" --> COMP
    VAL -- "Incomplete" --> LLM
    LLM --> VAL
    COMP --> DAG
    INT -- "State change" --> HAM
    HAM --> TOK
    TOK --> TX
    DAG --> REND["Deterministic Coverage-Checked Renderer"]
    TX --> REND
```

## Module Dependency Boundaries

```mermaid
flowchart LR
    CORE["engine_core/ (Domain-Independent Core)"]
    LIB["reference_domains/library/ (Portability Adapter)"]
    BRIDGE["industrial/core_adapter.py"]
    REL["industrial/relational_query.py"]
    APP["industrial/approval.py"]
    GRAPH["industrial/planning/graph.py"]
    IND["industrial/* (Primary Reference Domain)"]

    LIB --> CORE
    BRIDGE --> CORE
    REL --> BRIDGE
    IND --> APP
    IND --> GRAPH
```

- `engine_core/` contains zero imports from `industrial.*` or `reference_domains.*`, enforced via AST tests in `tests/test_phase11_m6_portability.py`.
- `industrial/approval.py` and `industrial/planning/graph.py` contain zero internal domain imports (also AST-enforced).
- `industrial/relational_query.py:shortest_join_path()` delegates directly to `engine_core.relational.shortest_join_path(..., directed=True)` with exact parity across all 144 `(source, target)` entity pairs.

For implementation-level coupling details and deferred engineering items, see [TECHNICAL_NOTES.md](TECHNICAL_NOTES.md).
