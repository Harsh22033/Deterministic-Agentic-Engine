# Security and Validation

## Secret Separation & Approval Signing
- **`APPROVAL_SIGNING_SECRET`** must be independent of `READER_API_KEY`, `OPERATOR_API_KEY`, and optional `OPERATOR_SECONDARY_API_KEY`.
- `require_signing_secret()` (`industrial/approval.py`) enforces minimum length `32`, minimum unique-character diversity (`8`), rejects placeholder substrings (`changeme`, `change-me`, `placeholder`, `your-secret`, `example-key`), and rejects secret reuse via `hmac.compare_digest`.
- Fails closed with HTTP `503` (never echoing secret values).
- Rotating `APPROVAL_SIGNING_SECRET` immediately invalidates all outstanding approval tokens.

## Authenticated Principal Derivation (`industrial/api.py`)
- Actor identity is derived solely from verified server-side credentials via constant-time comparison — never from request headers or body fields.
- Default deployment is **single-operator** (`OPERATOR_API_KEY` + `OPERATOR_ACTOR_ID`, default `"operator"`).
- An optional second operator identity (`OPERATOR_SECONDARY_API_KEY` + `OPERATOR_SECONDARY_ACTOR_ID`) enables cross-operator approval rejection; duplicate keys across any slot return HTTP `401`.

## Channel-Specific Email Authorization (`industrial/email_automation.py`)
- Every email inquiry resolves the sender against active customer records and verifies ownership of referenced orders, POs, and shipments.
- Explicitly mentioned foreign customer codes **or** multi-word company names (checked via `search_customers`, preposition-independent) raise `EmailOwnershipError("customer_ownership_mismatch")` — preventing silent substitution with the authenticated sender's own orders (fixed `M7-088` and `MS-06`).
- Rejected/clarified email replies return zero `evidence` and neutralize echoed identifier tokens in `Subject: Re: ...` headers.
- Note: simulated email processing does **not** authenticate SMTP/mailbox ownership; real Gmail OAuth integration is paused and excluded from this release.

## Query, DAG, and Prompt-Injection Defenses
- **No LLM-generated SQL:** All reads execute parameterized SQLAlchemy statements over explicit entity/column/relationship allowlists.
- **Independent tenant scoping:** Customer/tenant predicates are appended as top-level `AND` constraints in both `industrial/relational_query.py` and `engine_core/relational.py` so `OR`/`NOT` user predicates cannot bypass them.
- **Read/write separation:** `UNAUTHORIZED_EXECUTION` blocks destructive/mutating verbs (with narrow adjectival exemptions for `"ready to allocate"` / `"available to allocate"` / `"free to allocate"`).
- **Sensitive fields:** `FieldSpec.sensitive=True` (e.g., `members.email` in the library adapter) blocks projection and filtering.
- **Non-circular semantic validation:** Rejects incomplete plans, dropped relative clauses, dropped cross-entity filters, swapped aggregations, missing groupings, missing exclusions, and unrepresented proper names pre-execution.
