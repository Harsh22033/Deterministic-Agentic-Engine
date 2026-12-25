# Known Limitations

This repository is a research and engineering prototype for technical review, **not** a production-ready enterprise system.

1. **Unfamiliar phrasing requires live LLM fallback:** On the fresh blind-from-routing `m7_fresh_v1` dataset without live Qwen, deterministic complete factual coverage is **`5/75` (6.67%)** (with `50` cases routed safely to `planner_unavailable`). Deterministic execution excels on known/supported patterns and fails closed on unfamiliar ones; it is not universal NLU.
2. **Live Qwen baseline pending:** The sandbox had no access to `127.0.0.1:8081`, so hybrid deterministic + live Qwen accuracy, token consumption, and planning latency on `m7_fresh_v1` have not yet been measured.
3. **Single-operator default auth:** By default, one `OPERATOR_API_KEY` maps to one `OPERATOR_ACTOR_ID`. Multi-operator approval separation requires explicitly configuring `OPERATOR_SECONDARY_API_KEY` and `OPERATOR_SECONDARY_ACTOR_ID`. There is no OIDC/SSO or RBAC database.
4. **Simulated email only:** Mailbox ownership is not cryptographically verified (sender address matching only). Gmail OAuth integration is paused and excluded from this release.
5. **Single-warehouse default for legacy inventory tools:** Several read-only inventory helpers still default to `WH-01`, causing unnecessary refusals when users ask multi-warehouse inventory questions (11 cases in M7).
6. **Limited domain portability:** `engine_core/` (863 LOC) demonstrates structured-execution portability on `reference_domains/library/` (314 LOC, no NL parser). The primary `industrial/` package still contains 16 circular import cycles and 254 regex calls in `industrial/routing.py` (2,583 LOC).
7. **No large-scale load benchmarks or comparative agent benchmarks:** Offline latency numbers (`31–96 ms` mean) reflect small SQLite fixtures, not multi-million-row PostgreSQL deployments or live LLM inference latency.
8. **No comparative cost/latency superiority claim:** No head-to-head benchmark against a full LLM-only or ReAct agent baseline is included in this release.
