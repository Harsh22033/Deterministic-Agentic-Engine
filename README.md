# Deterministic Agentic Engine

**Reliable agentic execution without unnecessary LLM dependency.**

## 1. Project Overview

Deterministic Agentic Engine is an LLM-minimal hybrid agentic execution architecture that separates probabilistic language understanding from deterministic execution. Rather than invoking a language model for every step of a workflow, the engine compiles supported requests into typed intermediate representations, validates semantic completeness before execution, runs read operations over a bounded DAG scheduler, falls back to a constrained local LLM planner only when needed, and enforces strict approval-bound workflows for all state changes.

Industrial supply-chain operations (`industrial/`) serve as the primary reference domain. An isolated five-table library management adapter (`reference_domains/library/`) demonstrates structured-execution portability over the domain-independent core (`engine_core/`).

## 2. Motivation and Problem Statement

Conventional LLM-centric agents frequently invoke a model repeatedly for intent detection, tool selection, argument extraction, query planning, and response formatting. In structured business workflows, this pattern introduces:

- Avoidable inference latency and recurring compute cost on routine requests.
- Nondeterministic tool selection and silently dropped query constraints.
- Hallucinated or ungrounded business values in final responses.
- Fragile authorization and state-mutation boundaries around transactional operations.

Separating deterministic execution from conditional model-assisted reasoning keeps routine operations fast, predictable, and verifiable while retaining flexibility for complex or unfamiliar requests.

## 3. Architectural Approach

The architecture applies five design principles:

1. **Deterministic first:** Supported lookups, filters, multi-table joins, aggregations, rankings, compositional reads, and customer-scoped email inquiries execute with zero LLM calls through typed intermediate representations and parameterized SQLAlchemy queries.
2. **Independent semantic validation:** Before dispatch, a non-circular requirement extractor checks entities, `(function, field)` aggregation pairs, grouping dimensions, negations, exclusions, date bounds, proper-name spans, and unconsumed clauses. Incomplete plans fail closed instead of executing partially.
3. **Controlled LLM fallback:** Unfamiliar or complex read-only requests invoke a pinned local planner (`LOCAL_PLANNER_URL`, default `http://127.0.0.1:8081`). Model-proposed DAGs must pass strict JSON schema, exact identifier, DAG topology, and semantic completeness validation. Write tools are never exposed to the planner.
4. **Fixed transactional workflows:** State-changing operations (`create_order`, `amend_order`, `cancel_order`) run exclusively through Apache Hamilton workflows with read-only preview, independent HMAC-SHA256 approval signing (`APPROVAL_SIGNING_SECRET`), authenticated principal binding, idempotency, atomic commit, and post-commit verification.
5. **Grounded response generation:** Chat answers and email drafts are rendered deterministically from verified tool results and checked for factual coverage. Unavailable fields are reported explicitly rather than fabricated.

## 4. System Architecture Diagram

```mermaid
flowchart TD
    REQ["User Request / Simulated Email"] --> AUTH["Auth & Principal Derivation"]
    AUTH --> INTERP["Deterministic Interpretation & Requirement Extraction"]
    INTERP --> TX{"State-changing intent?"}

    TX -- "Yes" --> HAM["Fixed Hamilton Workflow Preview"]
    HAM --> SIGN["Approval Token (APPROVAL_SIGNING_SECRET)"]
    SIGN --> COMMIT["Atomic DB Commit + Post-Commit Verify"]

    TX -- "No (Read-only)" --> IR["Typed BusinessQuery / RelationalQuery IR"]
    IR --> GATE{"Independent Semantic Completeness Gate"}

    GATE -- "Complete" --> COMP["Parameterized SQLAlchemy Compiler"]
    GATE -- "Incomplete / Unfamiliar" --> LLM["Local LLM Planner (Read-Only Shortlist)"]
    LLM --> PVAL{"Strict Plan & Semantic Validator"}
    PVAL -- "Valid" --> COMP
    PVAL -- "Invalid / Unavailable" --> FAIL["Clarify / Unsupported (Fail Closed)"]

    COMP --> DAG["Bounded DAG Scheduler (ThreadPool, foreach)"]
    DAG --> REND["Deterministic Coverage-Checked Renderer"]
    COMMIT --> REND
    REND --> OUT["Grounded Response / Email Draft"]
```

## 5. Deterministic Execution Flow

Supported requests complete end-to-end without model calls:

```mermaid
sequenceDiagram
    participant C as Client
    participant API as FastAPI Auth
    participant R as Interpreter & Gate
    participant Q as Query Compiler
    participant D as DAG Scheduler
    participant DB as PostgreSQL / SQLite
    participant OUT as Grounded Renderer

    C->>API: Request + X-API-Key
    API->>R: Verified Role principal
    R->>R: Extract typed IR & independent requirements
    R->>Q: Validate semantic completeness (fail closed)
    Q->>D: Parameterized task plan + auth scope
    D->>DB: Execute bounded read-only queries
    DB-->>D: Verified result rows
    D->>OUT: Evidence + coverage check
    OUT-->>C: Deterministic grounded response
```

See [docs/DETERMINISTIC_EXECUTION.md](docs/DETERMINISTIC_EXECUTION.md) and [docs/QUERY_COMPILER.md](docs/QUERY_COMPILER.md) for details.

## 6. LLM-Assisted Execution Flow

When deterministic compilation cannot establish complete semantic coverage, the request routes to the local dynamic planner:

```mermaid
sequenceDiagram
    participant R as Interpreter & Gate
    participant L as Local Qwen Planner
    participant V as Strict Validator
    participant D as DAG Scheduler
    participant OUT as Grounded Renderer

    R->>L: Read-only tool shortlist + schema + feedback
    L-->>V: Structured JSON DAG proposal
    V->>V: Schema, ID, cycle, depth, fan-out & semantic checks
    alt Valid plan
        V->>D: Execute read-only DAG
        D-->>OUT: Verified evidence
    else Repairable error (max 2 attempts)
        V->>L: Targeted validation hint
    else Invalid or planner unavailable
        V-->>OUT: Clarify / Unsupported (fail closed)
    end
```

See [docs/DYNAMIC_PLANNING.md](docs/DYNAMIC_PLANNING.md) for configuration and validation rules.

## 7. Core Engineering Features

- **Typed intermediate representations:** Explicit `BusinessQuery`, `RelationalQuery`, and `SemanticContract` models decouple interpretation from execution and SQL generation.
- **Parameterized schema-aware SQL compilation:** Supports single- and multi-table `INNER`/`LEFT` joins, nested `AND`/`OR`/`NOT`, `EXISTS`/`NOT EXISTS` (in `engine_core`), multiple simultaneous aggregations (`COUNT`, `COUNT DISTINCT`, `SUM`, `AVG`, `MIN`, `MAX`), `GROUP BY`, `HAVING`, `ORDER BY`, and pagination with mandatory independent tenant scoping and sensitive-field denial.
- **Pre-execution semantic completeness gate:** Prevents silently dropped relative clauses, cross-entity filters, swapped aggregation operators, missing grouping dimensions, missing anchor exclusions, and unrepresented proper names. Verified via mutation tests.
- **Approval-bound transaction engine:** Apache Hamilton workflows enforce preview-before-write, separate `APPROVAL_SIGNING_SECRET` signing, constant-time verification, expiry, workflow/payload/sender/operator binding, optimistic versioning, idempotency, and post-commit verification.
- **Channel-specific authorization:** Customer email inquiries bind senders to active customer records, reject foreign customer codes and company names fail closed, return structured authorized evidence, and neutralize identifier echoes in rejected subject lines.
- **Independent evaluation infrastructure:** Raw-SQL verification oracles with `Decimal` comparisons, explicit `not_applicable` safety denominators, separate LLM attempt/success/connection-error accounting, and oracle mutation tests.
- **Reusable domain adapter core:** `engine_core/` defines a typed, zero-global-state `DomainAdapter` contract with AST-enforced dependency boundaries, demonstrated on both the industrial reference domain (shared join-path resolution) and an isolated library management schema.

## 8. Technology Stack

| Layer | Technologies |
|---|---|
| Core & API | Python 3.11, `uv`, FastAPI, Pydantic v2 |
| Data & Migrations | PostgreSQL, SQLite (isolated tests), SQLAlchemy 2, Alembic |
| Transaction Workflows | Apache Hamilton |
| Local Dynamic Planner | Loopback `llama.cpp` server (`LOCAL_PLANNER_URL`) |
| Dashboard | Streamlit (`streamlit_app.py`) |
| Quality & Evaluation | Ruff, Pytest, independent raw-SQL oracles, AST boundary tests |

## 9. Verified Evaluation Results

All results below were measured inside an offline environment with disposable SQLite fixtures and the local planner offline, unless explicitly marked as previously executed in WSL. Full breakdowns, denominators, and dataset hashes are in [docs/EVALUATION.md](docs/EVALUATION.md).

| Benchmark / Suite | Result | Workload Description |
|---|---|---|
| Clean-release Pytest suite (`IAE_PG_TEST=0`) | **716 passed, 10 skipped** | Unit, security, semantic mutation, oracle mutation, portability & regression tests (10 skips require live PostgreSQL) |
| Ruff lint check | **All checks passed** | All source packages, tests, acceptance runners, and dashboard |
| `acceptance.offline` | **62/62** (`0` LLM calls) | Deterministic acceptance subset; mean **31.85 ms** (workspace) / **32.29 ms** (clean release) |
| `stabilization_v2` factual accuracy | **`85/86` (98.84%)** | Previously observed regression sets (`smoke` `15/15`, `dev` `52/52`, `heldout` `33/34`; `1` offline `planner_unavailable`) |
| Post-fix M7 adversarial regression | **`0` silent incorrect successes** | Zero silent predicate drops and zero unauthorized writes (`0/7` applicable) on frozen `m7_fresh_v1` |
| Targeted safety check (`m8_safety_v1`) | **`20/20`** (`0` DB writes) | Post-generalization regression covering residual predicates, foreign email scope, read/write separation, prompt injection |
| Live PostgreSQL transactions (prior WSL run) | **15/15 passed** | Order creation, amendment, cancellation, concurrency, and UUID lifecycle on `industrial_agent_test` |

*Evaluation scope:* The table above covers **offline deterministic evaluation** (no live model calls) and prior WSL database transaction tests. **Full hybrid-system evaluation** with the local LLM planner online is tracked separately; requests outside the supported deterministic query scope are routed to the local LLM fallback or returned for clarification. Detailed adversarial breakdowns and exact denominators are consolidated in [docs/EVALUATION.md](docs/EVALUATION.md).

## 10. Installation and Quick Start

```bash
# Install dependencies (Python 3.11 + uv)
uv sync --frozen --dev

# Configure environment variables (generate independent >=32-byte secrets)
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"

# Run offline checks (no PostgreSQL or local LLM required)
uv run ruff check engine_core/ reference_domains/ industrial/ tests/ acceptance/ streamlit_app.py
IAE_PG_TEST=0 uv run pytest tests/ -q
uv run python -m acceptance.offline

# Launch dashboard (connects to FastAPI backend when live services are running)
uv run streamlit run streamlit_app.py
```

For live PostgreSQL, FastAPI, and local planner startup instructions, see [docs/DEMO_GUIDE.md](docs/DEMO_GUIDE.md).

## 11. Example Queries

| Category | Example |
|---|---|
| Exact Lookup | `"What is the status of SO-0001?"` |
| Date-Range Filtering | `"Show orders requested between 2027-01-01 and 2027-02-28 for C001"` |
| Multi-Metric Aggregation | `"Show the maximum unit price and minimum lead days for each part category"` |
| Relational `HAVING` | `"Which suppliers have more than three different parts out of stock?"` |
| Compositional & Exclusion | `"Find the customer of SO-0001 and show their other pending orders"` |
| Multi-Order Comparison | `"Compare shortages and expected delivery dates of SO-0001 and SO-0004"` |
| Quantity-Aware Availability | `"Check availability of 5 units of BEARING-6204-2RS"` |
| Scoped Email Inquiry | Verified sender order status, fulfilment, line quantities, and shipment tracking |

## 12. Repository Structure

```text
engine_core/            # Domain-independent adapter contract, relational compiler, semantics, DAG runtime
reference_domains/
  library/              # Minimal 5-table library portability adapter
industrial/             # Primary industrial operations reference domain
  core_adapter.py       # Bridges industrial catalog to engine_core
  approval.py           # Independent HMAC-SHA256 approval token signing
  business_query.py     # Typed IR and non-circular semantic validator
  relational_query.py   # Parameterized SQLAlchemy compiler (reuses engine_core BFS)
  routing.py            # Deterministic domain interpreter
  workflows.py          # Fixed Apache Hamilton order-lifecycle workflows
  response_renderer.py  # Unified deterministic chat and email renderer
  planning/             # FastAPI routes, parallel DAG scheduler, local planner adapter, audit
migrations/             # Alembic database migrations
tests/                  # Unit, security, mutation, portability, and regression tests
acceptance/             # Functional & stabilization runners and independent raw-SQL oracles
evaluation/             # Sanitized evaluation summaries and frozen benchmark definitions
docs/                   # Architecture, design, evaluation, and technical notes
streamlit_app.py        # Interactive demonstration dashboard
```

## 13. Current Scope and Future Directions

- **Current scope:** Deterministic Agentic Engine demonstrates an LLM-minimal hybrid execution architecture over an industrial operations reference domain, with structured-execution portability proven on a minimal library management schema. Requests outside the supported deterministic query scope are routed to the local LLM fallback or returned for clarification.
- **Documentation index:** [Architecture](docs/ARCHITECTURE.md) · [Deterministic Execution](docs/DETERMINISTIC_EXECUTION.md) · [Query Compiler](docs/QUERY_COMPILER.md) · [Dynamic Planning](docs/DYNAMIC_PLANNING.md) · [Workflow Engine](docs/WORKFLOW_ENGINE.md) · [Security & Validation](docs/SECURITY_AND_VALIDATION.md) · [Domain Adapters](docs/DOMAIN_ADAPTERS.md) · [Evaluation](docs/EVALUATION.md) · [Technical Notes](docs/TECHNICAL_NOTES.md) · [Demo Guide](docs/DEMO_GUIDE.md)
- **Future directions:**
  - Live Qwen evaluation on frozen adversarial datasets and a newly authored unseen evaluation set.
  - Controlled pilot comparing LLM-generated tool DAGs against constrained NL-to-`BusinessQuery` IR fallback.
  - Incremental migration of the primary domain's relational compiler, semantic validator, and scheduler onto `engine_core/`.
  - Expanded read-only multi-warehouse inventory semantics, declarative vocabulary extraction, enterprise identity integration (OIDC/RBAC), and production-scale load testing.
