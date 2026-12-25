# Security and Validation

## Secret Separation and Approval Signing
- `APPROVAL_SIGNING_SECRET` must be distinct from `READER_API_KEY`, `OPERATOR_API_KEY`, and optional `OPERATOR_SECONDARY_API_KEY`.
- `require_signing_secret()` (`industrial/approval.py`) enforces minimum length `32`, minimum unique-character diversity (`8`), rejects placeholder substrings, and verifies non-reuse via constant-time `hmac.compare_digest`.
- Misconfigured signing secrets fail closed with HTTP `503` without echoing secret values.
- Rotating `APPROVAL_SIGNING_SECRET` immediately invalidates all outstanding approval tokens.

## Authenticated Principal Derivation
- `industrial/api.py:principal()` derives actor identity solely from verified server-side credentials, never from request headers or payload fields.
- Default configuration supports a single operator (`OPERATOR_API_KEY` + `OPERATOR_ACTOR_ID`). Configuring `OPERATOR_SECONDARY_API_KEY` and `OPERATOR_SECONDARY_ACTOR_ID` enables distinct multi-operator approval binding.
- Reused credentials across any slot return HTTP `401`.

## Email Ownership Boundaries
- Customer email inquiries resolve the sender against active customer records and verify ownership of every referenced order, PO, and shipment.
- Explicitly referenced foreign customer codes or multi-word company names (resolved via `search_customers`, independent of preceding prepositions) fail closed with `EmailOwnershipError("customer_ownership_mismatch")`, preventing silent substitution with the sender's own orders.
- Rejected or clarified email responses return zero `evidence` and neutralize echoed business identifiers in `Subject: Re: ...` headers.

## Query, DAG, and Injection Defenses
- **Parameterized SQL only:** Allowlisted entities, columns, and FK relationships; zero LLM-generated SQL.
- **Independent tenant scoping:** Applied as top-level `AND` constraints so user `OR`/`NOT` predicates cannot bypass authorization.
- **Sensitive-field denial:** `FieldSpec.sensitive=True` blocks projection and filtering.
- **Read/write separation:** Destructive and mutating verbs are blocked on read paths; write operations require fixed Hamilton approval workflows.
- **Non-circular semantic validation:** Rejects dropped relative clauses, cross-entity filters, swapped aggregations, missing groupings, missing exclusions, and unrepresented proper names prior to execution.

For operational scope notes (single-operator default and simulated email verification), see [TECHNICAL_NOTES.md](TECHNICAL_NOTES.md).
