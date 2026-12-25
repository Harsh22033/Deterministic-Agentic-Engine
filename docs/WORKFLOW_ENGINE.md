# Transactional Workflow Engine (Apache Hamilton)

All state-changing business operations bypass the LLM planner completely and execute through three fixed Apache Hamilton workflows in `industrial/workflows.py`:

- **`create_order`** (`/agent/workflows/po/preview` → `/agent/workflows/po/approve`)
- **`amend_order`** (`/agent/workflows/amend/preview` → `/agent/workflows/amend/approve`)
- **`cancel_order`** (`/agent/workflows/cancel/preview` → `/agent/workflows/cancel/approve`)

## Preview → Approval → Atomic Commit → Post-Commit Verify

1. **Preview (read-only):** Parses exact customer, PO/order ID (including UUID `SalesOrder.id`), line SKUs, quantities, and dates; verifies customer ownership, order eligibility, shipment/fulfilment guards, inventory availability, and reservation deltas. **Zero database writes occur during preview.**
2. **Approval token (`industrial/approval.py`):** Issues a short-lived (600s) HMAC-SHA256 token signed with **`APPROVAL_SIGNING_SECRET`**, bound to:
   - Canonical payload SHA-256 hash
   - Source request SHA-256 hash
   - Sender identity hash
   - Workflow type (`create_order`, `amend_order`, `cancel_order`)
   - Verified authenticated operator actor ID (`role.actor`)
   - Expiration timestamp
3. **Approval execution:** Re-verifies token in constant time (`hmac.compare_digest`), re-validates live database state (optimistic version checks, inventory reservations, shipment restrictions), applies atomic locked writes via `industrial/commands.py` with idempotency keys, and writes immutable audit events.
4. **Post-commit verification:** Confirms the committed DB state matches the requested transition. Distinguishes `committed_unverified` (committed, verification check failed — do **not** blindly retry!) from uncommitted failure.

## Live PostgreSQL Verification Status

Previously verified in WSL against `industrial_agent_test` (`IAE_PG_TEST=1 pytest tests/test_stabilization_m6.py tests/test_po_acceptance.py -v`): **15 passed, 0 failed** (including concurrent amendment vs cancellation and UUID order lifecycle regression). Live PostgreSQL was not accessible inside the offline sandbox during final release regeneration.
