# Dynamic Planning (LLMCompiler-Style Fallback)

When a read-only request cannot be compiled deterministically with full semantic coverage, execution falls back to a pinned loopback `llama.cpp` server (`industrial/planning/local.py`).

## Configuration (`LOCAL_PLANNER_URL`)

- Read from `LOCAL_PLANNER_URL` (default `http://127.0.0.1:8081`).
- Validated strictly by `planner_url()`: `http`/`https` only, non-empty hostname, valid port (`1–65535`), **no** embedded credentials (`user:pass@`), **no** query strings, **no** fragments.
- Shared by both inference (`propose()`) and health probes (`/agent/health` and `health_check()`).
- User queries and request parameters can never override the configured endpoint.

## Constrained Planning Loop

1. **Tool shortlisting:** Only relevant registered **read-only** tools are exposed (no write tools, no raw SQL tool).
2. **Compact typed JSON schema:** The prompt passes explicit tool signatures, exported keys, canonical statuses, and any `routing_feedback` explaining why the direct route failed preflight validation.
3. **Bounded retries:** At most 2 attempts (`max_attempts`) with targeted correction hints for repairable validation errors.
4. **Strict validation:** Model-proposed plans must pass `decode()`, `validate()` (exact identifier preservation, status/date/numeric/sort/pagination checks, DAG acyclicity, depth `<=4`, fan-out limits), **and** the independent `validate_semantic_completeness()` gate.
5. **Honest offline handling:** `httpx.ConnectError` raises `Invalid("planner_unavailable")` and returns `status="unsupported"` with an explicit message (never conflated with successful inference or empty results). Timeouts raise `planning_timeout`.

## Future Research Note

A controlled live comparison between LLM-generated tool DAGs and constrained NL-to-`BusinessQuery` IR fallback remains pending live Qwen availability in WSL.
