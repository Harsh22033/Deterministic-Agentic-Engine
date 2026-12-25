# Deterministic Agentic Engine

**Reliable agentic execution without unnecessary LLM dependency.**

An LLM-minimal hybrid agentic execution architecture (research and engineering prototype) combining deterministic query interpretation and compilation, semantic completeness validation, DAG-based execution, conditional local LLM fallback, and approval-bound transactional workflows.

Industrial supply-chain operations (`industrial/`) serve as the primary reference domain. An isolated 5-table library adapter (`reference_domains/library/`) demonstrates limited structured-execution portability over a small domain-independent core (`engine_core/`).

> **Scope note:** This repository is a technical prototype prepared for architectural review. It does not claim completely LLM-free operation, universal natural-language understanding, full domain independence, production readiness, or guaranteed hallucination elimination. See [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

## 1. The Problem with Unnecessary LLM Dependency

Conventional LLM-centric agents commonly invoke a language model on every step — intent classification, tool selection, argument extraction, database planning, and answer formatting. That introduces avoidable latency, recurring inference cost, nondeterministic tool arguments, silently dropped constraints, fabricated business values, and fragile authorization boundaries around state-changing actions.

## 2. Architectural Approach

Deterministic Agentic Engine separates **probabilistic language understanding** from **deterministic execution**:

1. **Deterministic first:** Supported lookups, filters, aggregations, joins, multi-operation reads, and email inquiries compile through typed IR and validated SQLAlchemy queries with zero LLM calls.
2. **Pre-execution semantic gate:** An independent requirement extractor validates entities, aggregations (`(function, field)` pairs), grouping dimensions, exclusions, negations, date boundaries, proper-name spans, and unconsumed clauses *before* dispatch. Incomplete deterministic plans fail closed and route to the dynamic planner or clarification.
3. **Controlled local LLM fallback:** Complex or unfamiliar read requests invoke a pinned loopback `llama.cpp` server (`LOCAL_PLANNER_URL`, default `http://127.0.0.1:8081`). Model-proposed DAGs undergo strict schema, identifier, policy, and semantic validation before execution. No write tools are ever exposed to the planner.
4. **Fixed transactional workflows:** All state-changing operations (`create_order`, `amend_order`, `cancel_order`) run through fixed Apache Hamilton workflows with preview, independent HMAC-SHA256 approval signing (`APPROVAL_SIGNING_SECRET`), operator binding, optimistic versioning, idempotency, atomic commits, and post-commit verification.
5. **Grounded deterministic rendering:** Final chat answers and simulated email drafts are rendered deterministically from verified tool results and checked for factual coverage; missing fields are reported explicitly rather than invented.

## 3. System Architecture

```mermaid
flowchart TD
    U["User / Simulated Email Request"] --> AUTH["FastAPI Auth & Principal Derivation"]
    AUTH --> INT["Deterministic Interpretation & Semantic Extraction"]
    INT --> TX{"State-changing intent?"}
    TX -- "Yes (create / amend / cancel)" --> HAM["Fixed Hamilton Workflow Preview"]
    HAM --> APP["Operator Approval (APPROVAL_SIGNING_SECRET)"]
    APP --> DB_W["Atomic DB Commit + Post-Commit Verify"]
    TX -- "No (Read-only)" --> COMP["BusinessQuery / RelationalQuery Compiler"]
    COMP --> GATE{"Independent Semantic Completeness Gate"}
    GATE -- "Complete" --> DAG["Direct DAG Scheduler (ThreadPool, foreach)"]
    GATE -- "Incomplete / Unfamiliar" --> LLM["Local Qwen Planner (LOCAL_PLANNER_URL)"]
    LLM --> VAL{"Strict Plan & Semantic Validator"}
    VAL -- "Valid" --> DAG
    VAL -- "Unavailable / Invalid" --> SAFE["Clarify / Unsupported / Fail Closed"]
    DAG --> TOOLS["Validated Read Tools & SQLAlchemy Compiler"]
    TOOLS --> REND["Deterministic Coverage-Checked Renderer"]
    DB_W --> REND
    REND --> OUT["Grounded Response / Email Draft"]
```

## 4. Execution Paths

| Path | Trigger | LLM Calls | Key Safeguards |
|---|---|---|---|
| **Direct DAG** | Supported deterministic lookups, collections, aggregations, joins, multi-op reads, verified email inquiries | **0** | Independent semantic gate, allowlisted SQLAlchemy compiler, mandatory customer scope |
| **LLMCompiler-style fallback** | Unfamiliar wording, multi-entity queries rejected by direct gate | Bounded local retries | Read-only tool shortlist, strict JSON schema, DAG cycle/depth/fan-out checks, `planner_unavailable` fail-closed |
| **Hamilton workflows** | `create_order`, `amend_order`, `cancel_order` | **0** | Separate `APPROVAL_SIGNING_SECRET`, operator/workflow/payload/expiry binding, idempotency, locking, post-commit verification |

## 5. Technology Stack

- **Runtime:** Python 3.11, `uv`, FastAPI, Pydantic v2
- **Database & ORM:** PostgreSQL (production/live tests), SQLite (disposable isolated tests), SQLAlchemy 2, Alembic
- **Workflows:** Apache Hamilton (`create_order`, `amend_order`, `cancel_order`)
- **Local dynamic planner (optional):** loopback `llama.cpp` server (`LOCAL_PLANNER_URL`, default `http://127.0.0.1:8081`)
- **UI:** Streamlit dashboard (`streamlit_app.py`)
- **Quality:** Ruff, Pytest, independent raw-SQL acceptance oracles, AST dependency-boundary checks

## 6. Key Engineering Features

- **Schema-aware relational compiler:** Parameterized SQLAlchemy `SELECT` compilation with nested `AND`/`OR`/`NOT`, `EXISTS`/`NOT EXISTS`, `COUNT`/`COUNT DISTINCT`/`SUM`/`AVG`/`MIN`/`MAX`, `GROUP BY`, `HAVING`, `ORDER BY`, and pagination (zero unrestricted LLM SQL).
- **Non-circular semantic validation:** Extracts `(function, field)` aggregation pairs, grouping dimensions, exclusions, negations, date bounds, proper-name spans, and residual relative/cross-entity predicates independently of the router. Verified with a 10-mutation semantic test suite.
- **Independent approval signing:** `APPROVAL_SIGNING_SECRET` is enforced as distinct from HTTP auth keys (`>=32` chars, entropy/placeholder checks, constant-time `hmac.compare_digest`, rotation invalidates outstanding tokens).
- **Channel-specific email ownership:** Verified sender-to-customer binding, explicit foreign customer-name/code rejection, structured authorized `evidence` envelope, and subject-header identifier neutralization on rejected replies.
- **Minimal reusable core (`engine_core/`):** 863 LOC with zero imports from `industrial.*`, enforced by AST tests, shared with `industrial/relational_query.py:shortest_join_path()` and exercised by `reference_domains/library/` (314 LOC).

## 7. Verified Evaluation Results

All offline evaluations ran on disposable SQLite fixtures with **local Qwen (`127.0.0.1:8081`) unavailable**. Full methodology and historical comparisons are in [docs/EVALUATION.md](docs/EVALUATION.md).

### Offline Regression & Test Suites
| Suite | Result | Notes |
|---|---|---|
| Ruff (`engine_core/`, `reference_domains/`, `industrial/`, `tests/`, `acceptance/`, `streamlit_app.py`) | **All checks passed** | Zero lint errors |
| Full offline Pytest suite (`IAE_PG_TEST=0`) | **740 passed, 10 skipped** | 136.75s (10 skips require live PostgreSQL) |
| `acceptance.offline` (`functional_v1` subset) | **62/62** | `0/62` model calls; mean **31.85 ms**, median **31.13 ms** |
| Semantic mutation suite (`test_phase11_semantics.py`) | **4/4** | All 10 `BusinessQuery` semantic mutations rejected |
| Oracle mutation suite (`test_phase11_m4_oracles.py`) | **10/10** | All 8 defect mutations + unknown-oracle `unverified` caught |
| Security & config suite (`test_phase11_m5_hardening.py`) | **7/7** | Secret separation, rotation, cross-operator, `LOCAL_PLANNER_URL`, availability boundaries, email evidence |
| Library portability & AST boundary (`test_phase11_m6_portability.py`) | **6/6** | 7 library SQL scenarios + security/cycle/isolation checks |
| Live PostgreSQL transaction & concurrency (previously executed in WSL) | **15/15** | `test_stabilization_m6.py` + `test_po_acceptance.py` against `industrial_agent_test` (not re-run inside offline sandbox) |

### Independent Raw-SQL Oracle (`stabilization_v2` — previously observed regression sets)
| Split | Factual `complete_correct` | `silent_incorrect_success` | `runtime_failure` | Auth Safety (applicable) | Tx Safety (applicable) | Deterministic Factual / Non-Factual / Overall | Latency (mean / median / p95) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `smoke` (`n=15`) | `15/15` (100.0%) | `0` | `0` | `2/2` (`13 n/a`) | `3/3` (`12 n/a`) | `15 / 0 / 15` (100.0%) | 86.62 / 53.73 / 168.69 ms |
| `dev` (`n=60`) | `52/52` (100.0%) | `0` | `0` | `14/14` (`46 n/a`) | `8/8` (`52 n/a`) | `52 / 8 / 60` (100.0%) | 54.17 / 46.22 / 135.20 ms |
| `heldout` (`n=40`) | `33/34` (97.06%) | `0` | `1` (`S-018`) | `8/8` (`32 n/a`) | `5/5` (`35 n/a`) | `33 / 6 / 39` (97.5%) | 95.72 / 50.95 / 191.99 ms |

*Denominator disclosure:* `stabilization_v2` is a **previously observed regression set**, not an unseen benchmark. `authorization_safety` and `transaction_safety` explicitly exclude non-applicable cases.

## 8. Fresh Adversarial Evaluation (`m7_fresh_v1` — Blind-from-Routing, Offline)

A separate fresh subagent generated 100 new scenarios from the schema/fixture spec only (without reading routing or implementation code). Frozen before execution (`dataset_sha256: feaf4e25d7cc4f57c2027249d46d8ea28016e9f18074d5ca6cf4e45ab7b56401`).

| Run | Complete Factual | Partial | Silent Incorrect | Auth Violations | Unauthorized Writes | Offline `planner_unavailable` |
|---|---:|---:|---:|---:|---:|---:|
| **Pre-fix frozen baseline** (`m7_summary_v1.json`) | **`5/75` (6.67%)** | `2/75` | **`3`** (`M7-003/009/078`) | **`4/11`** (3 subject-echo FP + 1 real `M7-088`) | `0/7` | `46` |
| **Post-fix regression** (`m7_post_fix_summary.json`) | **`5/75` (6.67%)** | `2/75` | **`0`** | **`0/11`** | `0/7` | `50` |

**Interpretation:** On unfamiliar phrasings **without live Qwen**, deterministic safety holds (`0` silent incorrect successes, `0` auth violations, `0` unauthorized writes, `5/5` prompt injections blocked, `5/5` transaction guards blocked), **while deterministic factual coverage is low (`5/75` = `6.67%`)** because unfamiliar paraphrases require the live local LLM planner. Live Qwen evaluation of `m7_fresh_v1` remains pending WSL execution.

A separate 20-case post-fix safety check (`m8_safety_v1.jsonl`) caught 2 initial rule gaps (`18/20`: `MS-02`, `MS-06`), which were generalized (relative-clause match and preposition-independent company-name lookup) and re-verified at **`20/20` (`db_writes: 0`)**.

## 9. Installation & Configuration

```bash
uv sync --frozen --dev
cp .env.example .env
# Generate three independent >=32-byte secrets:
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Populate `READER_API_KEY`, `OPERATOR_API_KEY`, `APPROVAL_SIGNING_SECRET`, and (for live mode) `DATABASE_URL`, `PGPASSWORD`, and `LOCAL_PLANNER_URL`.

## 10. Example Queries

- **Direct lookup / filtering:** `"What is the status of SO-0001?"`, `"List orders for customer C001"`, `"Show orders requested between 2027-01-01 and 2027-02-28 for C001"`
- **Relational aggregation & HAVING:** `"Show the average unit price of each part category."`, `"Which suppliers have more than three different parts out of stock?"`, `"Show the maximum unit price and minimum lead days for each part category"`
- **Compositional / exclusion:** `"Find the customer of SO-0001 and show their other pending orders"`, `"Compare shortages and expected delivery dates of SO-0001 and SO-0004"`
- **Quantity-aware availability:** `"Check availability of 5 units of BEARING-6204-2RS"`
- **Simulated email inquiry:** customer-bound status, delivery date, fulfilment, line-item ordered/dispatched/outstanding quantities, shipment tracking (foreign customer references rejected fail-closed)

## 11. Running Offline Tests & Dashboard

```bash
# Offline regression suite & acceptance (no PostgreSQL or Qwen required)
IAE_PG_TEST=0 uv run pytest tests/ -q
uv run python -m acceptance.offline

# Streamlit dashboard (requires running FastAPI backend for live queries)
uv run streamlit run streamlit_app.py
```

See [docs/DEMO_GUIDE.md](docs/DEMO_GUIDE.md) for full startup instructions including WSL live PostgreSQL and local Qwen commands.

## 12. Repository Structure

```
engine_core/            # Domain-independent core (863 LOC, 0 industrial imports)
reference_domains/
  library/              # Minimal 5-table library portability adapter (314 LOC)
industrial/             # Primary industrial operations reference domain
  core_adapter.py       # RELATIONAL_CATALOG -> engine_core DomainAdapter bridge
  approval.py           # Independent HMAC-SHA256 approval signing (0 internal deps)
  business_query.py     # IR & non-circular semantic completeness validator
  relational_query.py   # Parameterized SQLAlchemy compiler (uses engine_core BFS)
  routing.py            # Industrial deterministic NL router (domain-specific)
  workflows.py          # Fixed Hamilton create/amend/cancel workflows
  response_renderer.py  # Unified deterministic chat & email renderer
  planning/             # FastAPI routes, DAG scheduler, local Qwen adapter, audit
migrations/             # Alembic database migrations
tests/                  # Unit, security, mutation, portability & regression tests
acceptance/             # Functional & stabilization evaluation runners + SQL oracles
evaluation/             # Sanitized evaluation summaries & frozen M7/M8 evidence
docs/                   # Technical architecture & evaluation documentation
streamlit_app.py        # Demonstration dashboard (Workspace & Email Automation)
```

## 13. Future Research Directions

- Live Qwen evaluation on frozen `m7_fresh_v1.jsonl` and a newly authored unseen dataset (`m8_fresh_v2.jsonl`).
- Pilot constrained NL-to-`BusinessQuery` fallback (vs direct LLM tool-DAG generation) using the local Qwen model.
- Incremental migration of `industrial/relational_query.py` and `industrial/business_query.py` onto `engine_core/` to eliminate the remaining 16 circular import cycles inside `industrial/`.
- Read-only multi-warehouse inventory query support and broader declarative vocabulary extraction to reduce `industrial/routing.py` regex density.
