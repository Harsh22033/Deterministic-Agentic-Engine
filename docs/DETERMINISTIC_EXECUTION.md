# Deterministic Execution Path

Requests supported by deterministic interpretation that pass the independent pre-execution semantic completeness gate execute end-to-end with zero LLM calls.

## Execution Stages

```mermaid
flowchart LR
    Q["Validated Request"] --> P["Policy & Read/Write Guard"]
    P --> E["Identifier & Intent Extraction"]
    E --> IR["BusinessQuery / RelationalQuery IR"]
    IR --> G["Independent Semantic Gate"]
    G -- "Pass" --> D["Parallel DAG Scheduler"]
    G -- "Fail / Incomplete" --> F["Dynamic Planner Fallback"]
    D --> R["Deterministic Coverage-Checked Renderer"]
```

1. **Policy & Read/Write Guard (`industrial/planning/plan.py`):** Blocks SQL/prompt injection patterns and imperative write requests while exempting adjectival readiness modifiers (`"ready to allocate"`, `"available to allocate"`, `"free to allocate"`).
2. **Identifier & Intent Extraction (`industrial/routing.py`):** Extracts exact identifiers, quantities, dates, canonical statuses, sorting, pagination, and relational query clauses.
3. **IR Construction (`industrial/business_query.py`, `industrial/relational_query.py`):** Produces typed `BusinessQuery` or `RelationalQuery` representations.
4. **Independent Semantic Completeness Gate (`validate_semantic_completeness`):**
   - Operates independently of `routing.classify()` (non-circular).
   - Rejects empty contracts on non-filler input.
   - Blocks unconsumed relative clauses, cross-entity shipment/inventory predicates on single `list_business_records` plans, and unfiltered inventory lists with qualifier terms.
   - Verifies exact `(function, field)` aggregation pairs, grouping dimensions, anchor exclusions (`exclude_order_id`), negations, `OR` predicates, proper-name spans, and customer authorization.
5. **Bounded Parallel Execution (`industrial/planning/execution.py`):** Dispatches validated read-only tasks over `ThreadPoolExecutor(max_workers=4)` with typed `$ref` scalar references, bounded `foreach` collection fan-out (`MAX_FANOUT=32`, `MAX_TOTAL_FANOUT=64`), cancellation events, and `Journal` audit logging.

When deterministic validation cannot establish full semantic coverage, execution never drops constraints silently; it routes to the local dynamic planner ([DYNAMIC_PLANNING.md](DYNAMIC_PLANNING.md)) or fails closed with `clarify` / `unsupported`.
