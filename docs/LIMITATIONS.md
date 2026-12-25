# Current Scope and Technical Notes

Material implementation constraints, coupling details, and live verification status have been consolidated into **[TECHNICAL_NOTES.md](TECHNICAL_NOTES.md)** and **[EVALUATION.md](EVALUATION.md)**.

Summary:
- **Execution scope:** Hybrid deterministic-first architecture with conditional local LLM fallback; unfamiliar natural-language requests require the live planner (`LOCAL_PLANNER_URL`) for high factual coverage.
- **Portability scope:** `engine_core/` demonstrates limited structured-execution portability via `reference_domains/library/` (structured IR/DAG, no NL parser) and shared directed BFS join-path resolution with `industrial/`.
- **Verification scope:** All offline checks, mutation tests, and clean-release tests are verified. Live Qwen inference on `m7_fresh_v1`, fresh networked dependency installation, and large-scale PostgreSQL benchmarks remain pending.
