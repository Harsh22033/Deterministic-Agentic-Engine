# Current Scope and Technical Notes

Material implementation constraints, coupling details, and live verification status have been consolidated into **[TECHNICAL_NOTES.md](TECHNICAL_NOTES.md)** and **[EVALUATION.md](EVALUATION.md)**.

Summary:
- **Execution scope:** Requests outside the supported deterministic query scope are routed to the local LLM fallback or returned for clarification. Offline deterministic evaluation is reported separately from full hybrid-system evaluation with the local planner online.
- **Portability scope:** `engine_core/` demonstrates limited structured-execution portability via `reference_domains/library/` (structured IR/DAG, no NL parser) and shared directed BFS join-path resolution with `industrial/`.
- **Verification scope:** All offline checks, mutation tests, and clean-release tests are verified. Full hybrid-system evaluation with live Qwen, fresh networked dependency installation, and large-scale PostgreSQL benchmarks remain pending.
