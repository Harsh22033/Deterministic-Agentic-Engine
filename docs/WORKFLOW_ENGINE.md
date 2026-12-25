# Transactional Workflow Engine

All state-changing business operations bypass the LLM planner and execute exclusively through three fixed Apache Hamilton workflows (`industrial/workflows.py`):

- **`create_order`** (`/agent/workflows/po/preview` → `/agent/workflows/po/approve`)
- **`amend_order`** (`/agent/workflows/amend/preview` → `/agent/workflows/amend/approve`)
- **`cancel_order`** (`/agent/workflows/cancel/preview` → `/agent/workflows/cancel/approve`)

## Workflow Lifecycle

```mermaid
flowchart LR
    REQ["Transaction Request"] --> PREV["Read-Only Preview (Hamilton DAG)"]
    PREV --> CHK{"Eligible?"}
    CHK -- "No" --> REV["human_review (0 writes)"]
    CHK -- "Yes" --> TOK["Issue HMAC Token (APPROVAL_SIGNING_SECRET)"]
    TOK --> APP["Operator Approval Endpoint"]
    APP --> VER["Verify Token, Revalidate Live DB State"]
    VER --> TX["Atomic Locked Commit + Audit Event"]
    TX --> POST{"Post-Commit Verify"}
    POST -- "Match" --> OK["succeeded"]
    POST -- "Mismatch" --> UNV["committed_unverified (Do Not Blindly Retry)"]
```

1. **Preview (read-only):** Extracts exact customer, order/PO reference (including UUID `SalesOrder.id`), line SKUs, quantities, and dates; checks ownership, shipment/fulfilment eligibility, inventory availability, and reservation deltas. Performs zero writes.
2. **Approval token (`industrial/approval.py`):** Short-lived (600s) HMAC-SHA256 token signed with `APPROVAL_SIGNING_SECRET`, bound to canonical payload hash, source hash, sender identity hash, workflow name, authenticated operator actor ID (`role.actor`), and expiration timestamp.
3. **Atomic execution:** Verifies signature in constant time, re-checks optimistic version locks and current database state, executes locked mutations via `industrial/commands.py` with idempotency keys, and records immutable audit events.
4. **Post-commit verification:** Independently confirms the committed database state, distinguishing `committed_unverified` from uncommitted failures so callers never blindly retry writes.

Live PostgreSQL transaction and concurrency verification status is recorded in [EVALUATION.md](EVALUATION.md) and [TECHNICAL_NOTES.md](TECHNICAL_NOTES.md).
