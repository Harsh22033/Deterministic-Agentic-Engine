# Deterministic Execution Path

When a request is supported by deterministic interpretation **and** passes the independent pre-execution semantic completeness gate, no LLM is invoked.

## Stages

1. **Policy & Read/Write Guard (`industrial/planning/plan.py:policy`):** Blocks SQL/prompt injection patterns and imperative write requests (`delete`, `drop`, `insert`, `adjust`, `allocate`, etc.), while distinguishing adjectival readiness questions (`"ready to allocate"`, `"available to allocate"`).
2. **Route & Intent Extraction (`industrial/routing.py`):** Identifies exact identifiers (`SO-XXXX`, `C001`, `S001`, `SHIP-XXXX`, `PUR-XXXX`, `PROD-XXXX`, SKUs incl. `BEARING-6204-2RS` and `OOS-PART-2`), quantities, dates, statuses, sorting, pagination, and relational query forms.
3. **IR Construction (`industrial/business_query.py`, `industrial/relational_query.py`):** Compiles structured `BusinessQuery` or `RelationalQuery` representations.
4. **Independent Semantic Completeness Gate (`validate_semantic_completeness`):**
   - Does **not** delegate to `routing.classify()` (non-circular).
   - Rejects empty contracts on non-filler input.
   - Rejects unconsumed relative clauses, cross-entity shipment/inventory predicates on simple `list_business_records`, and unfiltered inventory lists carrying qualifier terms.
   - Verifies exact `(function, field)` aggregation pairs, grouping dimensions, anchor exclusions (`exclude_order_id`), negations, `OR` logic, proper-name spans, and customer authorization.
5. **Bounded Parallel Execution (`industrial/planning/execution.py`):** Executes validated read-only tasks via `ThreadPoolExecutor(max_workers=4)` with typed `$ref` scalar references, bounded `foreach` collection fan-out (`MAX_FANOUT=32`, `MAX_TOTAL_FANOUT=64`), cancellation events, and `Journal` audit logging.

## Fail-Closed Fallback

If the deterministic plan fails `validate_semantic_completeness`, the request is never silently executed with dropped filters. It transitions to the local dynamic planner (`LOCAL_PLANNER_URL`) or returns `status="unsupported"` (`error_code="planner_unavailable"`) when the planner is offline.
