# Dynamic Planning (LLMCompiler-Style Fallback)

When deterministic compilation cannot establish complete semantic coverage for a read-only request, planning falls back to a pinned loopback `llama.cpp` server (`industrial/planning/local.py`).

## Endpoint Configuration

- Configured via `LOCAL_PLANNER_URL` (default `http://127.0.0.1:8081`).
- Validated by `planner_url()`: accepts `http`/`https` only, requires a valid hostname and port (`1–65535`), and rejects embedded credentials, query strings, and fragments.
- Shared across inference (`propose()`) and health probes (`/agent/health` and `health_check()`).
- Cannot be overridden by user queries or request parameters.

## Constrained Planning Pipeline

1. **Read-only tool shortlisting:** Exposes only relevant registered read tools. Write tools and raw SQL tools are never offered to the model.
2. **Compact typed schema prompt:** Supplies argument types, exported fields, canonical statuses, and structured `routing_feedback` describing any failed preflight check.
3. **Bounded repair loop:** At most 2 attempts (`max_attempts`) with targeted validation hints on repairable errors.
4. **Strict validation before execution:** Every model-proposed DAG must pass `decode()`, `validate()` (exact identifier preservation, filter/sort/pagination checks, DAG acyclicity, depth `<=4`, fan-out bounds), and the independent `validate_semantic_completeness()` gate.
5. **Explicit offline reporting:** `httpx.ConnectError` raises `Invalid("planner_unavailable")` and surfaces `status="unsupported"` rather than empty results or misclassified inference errors. Timeouts surface `planning_timeout`.

Evaluating constrained NL-to-`BusinessQuery` IR fallback against direct LLM tool-DAG generation with live Qwen remains a future research experiment.
