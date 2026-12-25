"""Unified deterministic, coverage-checked business response renderer.

Shared by Agent Workspace (chat) and Email Automation (unsent drafts).
No LLM calls; strictly renders verified execution evidence and transaction states.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import Field

from .schemas import Contract

INSUFFICIENT = "The verified results are insufficient to answer this request."
_INTERNAL_LEAK_RE = re.compile(
    r"\b(?:approval_token|payload_sha256|execution_id|idempotency_key|sqlstate)\b|\"_source\"|\"_sender\"|\bSELECT\s+.+\s+FROM\b",
    re.IGNORECASE,
)


def fmt_num(value: Any) -> str:
    """Format Decimal/numeric values cleanly without trailing zeros or noise."""
    if value is None:
        return "unavailable"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, Decimal)):
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            return str(value)
        if not d.is_finite():
            return str(value)
        text = format(d.normalize(), "f")
        return "0" if text == "-0" else text
    if isinstance(value, float):
        try:
            d = Decimal(str(value))
            text = format(d.normalize(), "f")
            return "0" if text == "-0" else text
        except InvalidOperation:
            return str(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+\.\d+", value.strip()):
        try:
            d = Decimal(value.strip())
            text = format(d.normalize(), "f")
            return "0" if text == "-0" else text
        except InvalidOperation:
            return value
    return str(value)


class PaginationMeta(Contract):
    total: int = Field(ge=0)
    shown: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
    has_more: bool = False
    summary: str = ""


class TableBlock(Contract):
    title: str
    columns: tuple[str, ...] = ()
    rows: tuple[dict[str, Any], ...] = ()
    caption: str = ""


class FactItem(Contract):
    entity_id: str | None = None
    attribute: str
    value: Any = None
    source_tool: str
    task_id: int | None = None


class CoverageIssue(Contract):
    code: str
    detail: str


class CoverageReport(Contract):
    complete: bool
    issues: tuple[CoverageIssue, ...] = ()
    missing_attributes: tuple[str, ...] = ()
    missing_entities: tuple[str, ...] = ()
    partial_failures: tuple[str, ...] = ()
    unverified_commit: bool = False


Outcome = Literal[
    "complete",
    "partial",
    "empty",
    "clarification",
    "authorization_rejected",
    "approval_required",
    "rejected",
    "committed",
    "committed_unverified",
    "failed",
    "stale_approval",
    "unsupported",
]


class RenderedResponse(Contract):
    channel: Literal["chat", "email"]
    outcome: Outcome
    completeness_status: Literal["complete", "partial", "incomplete", "not_applicable"]
    transaction_status: str | None = None
    requested_operations: tuple[str, ...] = ()
    requested_attributes: tuple[str, ...] = ()
    entity_ids: tuple[str, ...] = ()
    verified_facts: tuple[FactItem, ...] = ()
    tables: tuple[TableBlock, ...] = ()
    evidence_refs: tuple[dict[str, Any], ...] = ()
    missing_information: tuple[str, ...] = ()
    clarification_needed: str | None = None
    pagination: PaginationMeta | None = None
    answer: str
    email_body: str | None = None
    coverage: CoverageReport
    projected: bool = False


def _row_kv(item: dict[str, Any]) -> str:
    return ", ".join(
        f"{k}={v if v is not None else 'unavailable'}" for k, v in item.items()
    )


def _format_evidence_block(record: dict[str, Any]) -> tuple[list[str], TableBlock | None, PaginationMeta | None]:
    name, data = record["tool"], record["data"]
    title = (
        "Candidates for review"
        if name.startswith("search_")
        else name.replace("_", " ")
    )
    lines = [f"{title} ({_row_kv(record.get('arguments') or {})})"]
    pagination = None
    table = None

    if isinstance(data, dict) and "rows" in data and "columns" in data:
        rows = list(data["rows"])
        total = int(data.get("total", len(rows)))
        offset = int(data.get("offset", 0))
        limit = max(1, int(data.get("limit", len(rows) or 1)))
        has_more = offset + len(rows) < total
        lines.append(f"total={total} offset={offset} page_size={len(rows)}")
        if has_more:
            lines.append(f"Showing {offset + 1}–{offset + len(rows)} of {total} matching records.")
        lines.extend(_row_kv(item) for item in rows)
        for note in data.get("notes") or ():
            lines.append(f"Note: {note}")
        pagination = PaginationMeta(
            total=total,
            shown=len(rows),
            limit=limit,
            offset=offset,
            has_more=has_more,
            summary=(
                f"Showing {offset + 1}–{offset + len(rows)} of {total}"
                if rows
                else f"0 of {total} matching records"
            ),
        )
        table = TableBlock(
            title=title.capitalize(),
            columns=tuple(data["columns"]),
            rows=tuple(rows),
            caption=pagination.summary,
        )
    elif isinstance(data, dict) and "records" in data:
        rows = list(data["records"])
        total = int(data.get("total", len(rows)))
        offset = int(data.get("offset", 0))
        limit = max(1, int(data.get("limit", len(rows) or 1)))
        has_more = offset + len(rows) < total
        lines.append(f"total={total} offset={offset} page_size={len(rows)}")
        if has_more:
            lines.append(f"Showing {offset + 1}–{offset + len(rows)} of {total} matching records.")
        lines.extend(_row_kv(item) for item in rows)
        pagination = PaginationMeta(
            total=total,
            shown=len(rows),
            limit=limit,
            offset=offset,
            has_more=has_more,
            summary=(
                f"Showing {offset + 1}–{offset + len(rows)} of {total}"
                if rows
                else f"0 of {total} matching records"
            ),
        )
        cols = tuple(rows[0].keys()) if rows and isinstance(rows[0], dict) else ()
        table = TableBlock(
            title=title.capitalize(),
            columns=cols,
            rows=tuple(r for r in rows if isinstance(r, dict)),
            caption=pagination.summary,
        )
    else:
        items = data if isinstance(data, list) else [data]
        dict_rows = []
        for item in items:
            if isinstance(item, dict):
                lines.append(_row_kv(item))
                dict_rows.append(item)
            else:
                lines.append(str(item))
        if dict_rows:
            table = TableBlock(
                title=title.capitalize(),
                columns=tuple(dict_rows[0].keys()),
                rows=tuple(dict_rows),
            )
    return lines, table, pagination


def validate_response_coverage(
    *,
    text: str,
    outcome: Outcome,
    requested_attributes: tuple[str, ...] = (),
    expected_entities: tuple[str, ...] = (),
    present_entities: tuple[str, ...] = (),
    partial_failures: tuple[str, ...] = (),
    unverified_commit: bool = False,
    evidence: dict[Any, dict[str, Any]] | None = None,
    channel: Literal["chat", "email"] = "chat",
    check_internal_leaks: bool = True,
) -> CoverageReport:
    """Detect missing attributes, missing entities, partial failures, leaks and misleading success."""
    issues: list[CoverageIssue] = []
    missing_attrs: list[str] = []
    missing_ents: list[str] = []

    if outcome == "complete" and partial_failures:
        issues.append(
            CoverageIssue(
                code="hidden_partial_failure",
                detail="Outcome reported complete despite partial task failures.",
            )
        )
    if unverified_commit and outcome == "committed":
        issues.append(
            CoverageIssue(
                code="misleading_success_status",
                detail="Unverified commit must not be reported as committed/succeeded.",
            )
        )
    if check_internal_leaks and _INTERNAL_LEAK_RE.search(text or ""):
        issues.append(
            CoverageIssue(
                code="internal_metadata_leak",
                detail=f"Internal metadata token leaked in {channel} response text.",
            )
        )

    present_set = set(present_entities)
    for ent in expected_entities:
        if ent and ent not in present_set and ent not in (text or ""):
            missing_ents.append(ent)
            issues.append(
                CoverageIssue(
                    code="missing_entity",
                    detail=f"Expected entity {ent} is missing from final response.",
                )
            )

    if evidence:
        available_keys: set[str] = set()
        for rec in evidence.values():
            data = rec.get("data")
            rows = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
            for row in rows:
                if isinstance(row, dict):
                    available_keys.update(row.keys())
        for attr in requested_attributes:
            if attr not in available_keys and attr.replace("_", " ") not in (text or "").casefold():
                missing_attrs.append(attr)
                issues.append(
                    CoverageIssue(
                        code="missing_requested_attribute",
                        detail=f"Requested attribute '{attr}' is not verified in evidence.",
                    )
                )

    return CoverageReport(
        complete=not issues,
        issues=tuple(issues),
        missing_attributes=tuple(dict.fromkeys(missing_attrs)),
        missing_entities=tuple(dict.fromkeys(missing_ents)),
        partial_failures=tuple(partial_failures),
        unverified_commit=unverified_commit,
    )


def render_execution_response(
    *,
    question: str,
    classified,
    plan,
    query,
    evidence: dict[Any, dict[str, Any]],
    failures: dict[Any, str] | None = None,
) -> RenderedResponse:
    """Single non-overlapping deterministic renderer for Agent Workspace execution."""
    failures = failures or {}
    visible = {k: v for k, v in evidence.items() if v["tool"] != "resolve_master_name"}
    evidence_refs = tuple(
        {
            "task_id": tid,
            "tool": rec["tool"],
            "execution_id": rec.get("execution_id"),
            "partial": bool(rec.get("partial")),
        }
        for tid, rec in evidence.items()
    )
    partial_failures = tuple(
        f"{rec['tool']}:partial"
        for rec in evidence.values()
        if rec.get("partial")
    ) + tuple(f"task_{tid}:{err}" for tid, err in failures.items())

    requested_ops = tuple(dict.fromkeys(t.tool for t in plan.tasks)) if plan else ()
    requested_attrs = tuple(
        dict.fromkeys(
            attr
            for op in (query.operations if query is not None else ())
            for attr in (op.projection or ())
        )
    )
    expected_entities: list[str] = []
    if classified is not None and getattr(classified, "entities", None) is not None:
        ents = classified.entities
        expected_entities.extend(ents.orders)
        expected_entities.extend(ents.parts)
        expected_entities.extend(ents.customers)
        expected_entities.extend(ents.shipments)

    verified_facts: list[FactItem] = []
    present_entities: set[str] = set()
    tables: list[TableBlock] = []
    pagination: PaginationMeta | None = None
    projected = False
    outcome: Outcome = "complete"
    rendered_text = ""

    # Collect facts and entity IDs from visible evidence.
    for tid, rec in visible.items():
        data = rec["data"]
        rows = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            eid = (
                row.get("id")
                or row.get("order_id")
                or row.get("code")
                or row.get("part_code")
                or row.get("customer_code")
                or row.get("shipment_id")
            )
            if eid is not None:
                present_entities.add(str(eid))
            for k, v in row.items():
                if not isinstance(v, (dict, list)):
                    verified_facts.append(
                        FactItem(
                            entity_id=str(eid) if eid is not None else None,
                            attribute=k,
                            value=v,
                            source_tool=rec["tool"],
                            task_id=int(tid) if str(tid).isdigit() else None,
                        )
                    )

    first = next(iter(evidence.values()), {})
    has_master_foreach = bool(
        plan
        and any(t.tool == "resolve_master_name" for t in plan.tasks)
        and any(t.foreach for t in plan.tasks)
    )
    is_compare_suff = bool(
        classified is not None
        and classified.operation == "compare"
        and evidence
        and all(item["tool"] == "check_order_inventory_sufficiency" for item in evidence.values())
    )
    has_projection = bool(
        query is not None and any(op.projection for op in query.operations)
    )

    # Single prioritized branch selection — NO overlapping overwrites!
    if first.get("tool") == "resolve_po_party" and (
        first["data"].get("decision", "resolved") != "resolved" or not has_projection
    ):
        party = first["data"]
        decision = party.get("decision", "resolved")
        if decision != "resolved":
            outcome = "clarification" if decision == "clarify" else "unsupported"
            rendered_text = party["message"]
        else:
            outcome = "complete"
            rendered_text = (
                f"{party['message']} ({party['order_id']}) — "
                f"{party['name']} ({party['code']})"
            )
    elif first.get("tool") == "order_portfolio":
        metric = first["arguments"]["metric"]
        label = {
            "blocked_customers": "Customers with insufficient stock for pending orders",
            "common_shortages": "Parts short on at least two pending orders",
            "outstanding_value": "Outstanding line value for open, reserved and partial orders",
        }[metric]
        rows_data = list(first["data"] or [])
        row_lines = [
            ", ".join(f"{k}={v}" for k, v in row.items() if v is not None)
            for row in rows_data
        ]
        rendered_text = label + "\n" + ("\n".join(row_lines) or "No matching records.")
        if metric != "outstanding_value":
            rendered_text += "\nEach order assessed independently. Shared stock is not jointly allocated."
        if rows_data:
            tables.append(
                TableBlock(
                    title=label,
                    columns=tuple(rows_data[0].keys()),
                    rows=tuple(rows_data),
                )
            )
        else:
            outcome = "empty"
    elif is_compare_suff:
        lines = ["Independent inventory snapshots. Shared stock is not jointly allocated."]
        comp_rows: list[dict[str, Any]] = []
        for item in evidence.values():
            data = item["data"]
            suff_label = data["sufficient"] if data["sufficient"] is not None else "unavailable"
            lines.append(f"{data['order_id']} — {data['assessment']}, sufficient={suff_label}")
            for r in data["lines"]:
                shortage = r["shortage"] if r["shortage"] is not None else "unavailable"
                lines.append(f"{r['part_code']}: outstanding={r['outstanding']}, shortage={shortage}")
                comp_rows.append(
                    {
                        "order_id": data["order_id"],
                        "part_code": r["part_code"],
                        "assessment": data["assessment"],
                        "sufficient": suff_label,
                        "outstanding": fmt_num(r["outstanding"]),
                        "shortage": fmt_num(r["shortage"]) if r["shortage"] is not None else "unavailable",
                    }
                )
        tables.append(
            TableBlock(
                title="Order inventory sufficiency comparison",
                columns=("order_id", "part_code", "assessment", "sufficient", "outstanding", "shortage"),
                rows=tuple(comp_rows),
                caption="Independent snapshots; shared stock is not jointly allocated.",
            )
        )
        rendered_text = "\n".join(lines)
    elif has_master_foreach and not has_projection:
        lines = []
        cmp_rows = []
        for task in plan.tasks:
            if not task.foreach:
                continue
            rows = evidence[task.id]["data"]
            orders = evidence[task.foreach.collection.task_id()]["data"]
            if len(rows) != len(orders):
                raise ValueError("incomplete_collection")
            if not orders:
                lines.append("No matching orders.")
                outcome = "empty"
            for order, row in zip(orders, rows, strict=True):
                if row.get("order_id", order["id"]) != order["id"]:
                    raise ValueError("invalid_collection_result")
                if task.tool == "check_order_inventory_sufficiency":
                    val = {True: "sufficient", False: "shortage", None: "unavailable"}[row["sufficient"]]
                    lines.append(f"{order['id']} — inventory {val}")
                    cmp_rows.append({"order_id": order["id"], "inventory": val})
                else:
                    lines.append(
                        order["id"]
                        + " — "
                        + ", ".join(f"{k}={v}" for k, v in row.items() if k != "lines")
                    )
                    cmp_rows.append({"order_id": order["id"]} | {k: v for k, v in row.items() if k != "lines"})
        if any(t.tool == "check_order_inventory_sufficiency" for t in plan.tasks):
            lines.append("Each order is assessed independently. Shared stock is not jointly allocated.")
        if cmp_rows:
            tables.append(
                TableBlock(
                    title="Order results",
                    columns=tuple(cmp_rows[0].keys()),
                    rows=tuple(cmp_rows),
                )
            )
        rendered_text = "\n".join(lines)
    elif has_projection:
        independent = sum(not task.dependencies for task in plan.tasks)
        lines = []
        for task, op in zip(plan.tasks, query.operations, strict=True):
            item = evidence[task.id]
            if independent > 1 and task.tool == "check_inventory":
                blk, tbl, pg = _format_evidence_block(item)
                lines.extend(blk)
                if tbl:
                    tables.append(tbl)
                if pg and pagination is None:
                    pagination = pg
            elif op.projection and task.foreach:
                orders = evidence[task.foreach.collection.task_id()]["data"]
                proj_rows = []
                for order, row in zip(orders, item["data"], strict=True):
                    lines.append(
                        order["id"]
                        + " — "
                        + ", ".join(f"{k}={row[k] or 'unavailable'}" for k in op.projection)
                    )
                    proj_rows.append(
                        {"order_id": order["id"]}
                        | {k: row[k] if row[k] is not None else "unavailable" for k in op.projection}
                    )
                if proj_rows:
                    tables.append(
                        TableBlock(
                            title="Projected order details",
                            columns=tuple(proj_rows[0].keys()),
                            rows=tuple(proj_rows),
                        )
                    )
            elif op.projection:
                data = item["data"]
                if not isinstance(data, dict) or any(k not in data for k in op.projection):
                    raise ValueError("missing_requested_output")
                identifier = data.get("code") or next(iter((item.get("arguments") or {}).values()), "")
                values = [
                    f"{k.replace('_', ' ').title()}: {data[k] if data[k] is not None else 'unavailable'}"
                    for k in op.projection
                ]
                lines.append(f"{identifier} — " + ", ".join(values))
            elif task.tool != "resolve_master_name" and (
                task.tool != "get_order_status"
                or "status" in question.lower()
                or not any(task.id in child.dependencies for child in plan.tasks)
            ):
                if task.foreach and task.tool == "check_order_inventory_sufficiency":
                    lines.extend(
                        f"{row['order_id']} — sufficient={row['sufficient']}"
                        for row in item["data"]
                    )
                    lines.append("Each order is assessed independently.")
                else:
                    blk, tbl, pg = _format_evidence_block(item)
                    lines.extend(blk)
                    if tbl:
                        tables.append(tbl)
                    if pg and pagination is None:
                        pagination = pg
        rendered_text = "\n".join(lines)
        projected = True
    else:
        lines = []
        for record in visible.values():
            blk, tbl, pg = _format_evidence_block(record)
            lines.extend(blk)
            if tbl:
                tables.append(tbl)
            if pg and pagination is None:
                pagination = pg
        rendered_text = "\n".join(lines) or INSUFFICIENT
        if not visible:
            outcome = "empty"

    if partial_failures and outcome == "complete":
        outcome = "partial"
        rendered_text += (
            "\nNote: Some requested information could not be fully verified ("
            + ", ".join(partial_failures)
            + ")."
        )

    coverage = validate_response_coverage(
        text=rendered_text,
        outcome=outcome,
        requested_attributes=requested_attrs,
        expected_entities=tuple(dict.fromkeys(expected_entities)),
        present_entities=tuple(sorted(present_entities)),
        partial_failures=partial_failures,
        evidence=visible,
        channel="chat",
    )
    completeness: Literal["complete", "partial", "incomplete", "not_applicable"] = (
        "not_applicable"
        if outcome in {"clarification", "unsupported", "empty"}
        else "partial"
        if outcome == "partial"
        else "complete"
        if coverage.complete
        else "incomplete"
    )
    return RenderedResponse(
        channel="chat",
        outcome=outcome,
        completeness_status=completeness,
        requested_operations=requested_ops,
        requested_attributes=requested_attrs,
        entity_ids=tuple(sorted(present_entities)),
        verified_facts=tuple(verified_facts),
        tables=tuple(tables),
        evidence_refs=evidence_refs,
        missing_information=coverage.missing_attributes + coverage.missing_entities,
        pagination=pagination,
        answer=rendered_text,
        coverage=coverage,
        projected=projected,
    )


def render_transaction_message(workflow: str | None, response: dict[str, Any]) -> tuple[Outcome, str, str]:
    """Return (outcome, transaction_status, customer_facing_body) for all lifecycle states.

    Covers all 9 required states plus committed_unverified (never advises blind retry).
    """
    status = response.get("status")
    wf = workflow or response.get("workflow") or response.get("transaction_kind") or "create_order"
    payload = response.get("payload") or {}
    order_id = (
        payload.get("order_id")
        or (((response.get("result") or {}).get("data")) or {}).get("id")
        or ""
    )
    ref = f" for order {order_id}" if order_id else ""

    if status == "rejected":
        return (
            "rejected",
            f"{wf}:rejected",
            f"We reviewed your request{ref}. It was declined during operator review; no changes have been applied to your order.",
        )
    if status == "stale_approval" or response.get("reason") == "stale_approval":
        return (
            "stale_approval",
            f"{wf}:stale_approval",
            f"Your request{ref} requires renewed review because the order changed after the initial preview. No changes were applied; please request a fresh validation.",
        )
    if status == "committed_unverified":
        return (
            "committed_unverified",
            f"{wf}:committed_unverified",
            f"Your request{ref} appears to have been committed, but post-commit verification did not complete. Please do not resubmit; our team is inspecting the order state before sending final confirmation.",
        )
    if status == "human_review":
        reasons = response.get("reasons") or (
            [response["reason"]] if response.get("reason") else []
        )
        detail = f" ({', '.join(reasons)})" if reasons else ""
        if wf == "amend_order":
            return (
                "clarification",
                "amend_order:human_review",
                f"We received your order amendment request{ref}. It could not be approved automatically{detail}. No changes have been applied to your order; an operator will review it.",
            )
        if wf == "cancel_order":
            return (
                "clarification",
                "cancel_order:human_review",
                f"We received your order cancellation request{ref}. It could not be approved automatically{detail}. Your order has not been cancelled; an operator will review it.",
            )
        return (
            "clarification",
            f"{wf}:human_review",
            "We received your message. Some details need review before we can confirm or process the request. An operator will review it.",
        )
    if status == "approval_required":
        if wf == "amend_order":
            return (
                "approval_required",
                "amend_order:awaiting_approval",
                f"We received your amendment request{ref}. Its details were checked against the provided message and our current records. It is under review awaiting operator approval; no changes have been applied yet.",
            )
        if wf == "cancel_order":
            return (
                "approval_required",
                "cancel_order:awaiting_approval",
                f"We received your cancellation request{ref}. Its details were checked against the provided message and our current records. It is under review awaiting operator approval; the order has not been cancelled yet.",
            )
        return (
            "approval_required",
            "create_order:awaiting_approval",
            "We received your purchase order. Its details were checked against the provided message and our current records. It is awaiting operator approval; no order has been placed yet.",
        )
    if status == "succeeded":
        data = ((response.get("result") or {}).get("data")) or {}
        if data.get("id"):
            if wf == "amend_order":
                lines = ((response.get("verified_state") or {}).get("lines")) or []
                line_text = (
                    " Updated lines: "
                    + "; ".join(
                        f"{ln['part_code']} = {fmt_num(ln['quantity'])}" for ln in lines
                    )
                    + "."
                    if lines
                    else ""
                )
                return (
                    "committed",
                    "amend_order:committed",
                    f"Your amendment for order {data['id']} has been confirmed and committed. Status: {data.get('status')}, requested delivery: {data.get('requested_date')}, version: {data.get('version')}.{line_text}",
                )
            if wf == "cancel_order":
                return (
                    "committed",
                    "cancel_order:committed",
                    f"Your order {data['id']} has been cancelled and any active inventory holds have been released. Status: {data.get('status')}, version: {data.get('version')}.",
                )
            return (
                "committed",
                "create_order:committed",
                f"Your purchase order {data.get('customer_po', '')} has been confirmed as sales order {data['id']} (status: {data.get('status')}, requested delivery: {data.get('requested_date')}).",
            )
        return (
            "committed_unverified",
            f"{wf}:committed_unverified",
            "Your request is being reviewed; no transaction has been confirmed.",
        )
    return (
        "failed",
        f"{wf}:failed",
        f"We could not complete your request{ref}. No database changes were committed. Please contact our team for assistance.",
    )


def render_email_reply(
    sender: str,
    subject: str,
    response: dict[str, Any],
    *,
    inquiry_summary: str | None = None,
) -> RenderedResponse:
    """Unified deterministic, coverage-checked customer email draft renderer."""
    status = response.get("status")
    workflow = response.get("workflow") or response.get("transaction_kind")
    tx_status = None
    unverified_commit = False
    outcome: Outcome = "complete"
    partial_failures: list[str] = []

    if status == "clarify" and response.get("route") == "identity_verification":
        outcome = "authorization_rejected"
        body = response["answer"]
    elif (
        workflow in {"create_order", "amend_order", "cancel_order"}
        and status in {
            "approval_required",
            "human_review",
            "rejected",
            "stale_approval",
            "committed_unverified",
            "failed",
            "succeeded",
        }
    ) or status in {
        "human_review",
        "approval_required",
        "rejected",
        "stale_approval",
        "committed_unverified",
    }:
        outcome, tx_status, body = render_transaction_message(workflow, response)
        unverified_commit = outcome == "committed_unverified"
    elif response.get("error_code"):
        outcome = "failed"
        body = "We could not verify the requested information at this time. Please contact our team for assistance."
    else:
        for tid, rec in (response.get("evidence") or {}).items():
            if rec.get("partial"):
                partial_failures.append(f"{rec.get('tool', tid)}:partial")
        body = inquiry_summary or (
            response.get("answer")
            or "We could not verify enough information to answer this request."
        )
        if partial_failures:
            outcome = "partial"
            body += " Note: Some requested details could not be fully verified at this time."

    greeting = sender.strip() or "Customer"
    safe_subject = subject.strip()
    if (
        outcome in {"clarification", "authorization_rejected", "unsupported", "failed"}
        or status in {"clarify", "forbidden", "unsupported"}
    ) and re.search(
        r"\b(?:SO-\d+|PO-[A-Za-z0-9-]+|SHIP-\d+|PUR-\d+|PROD-\d+|C\d{3}|S\d{3})\b",
        safe_subject,
        re.IGNORECASE,
    ):
        # Defense-in-depth: avoid reflecting caller-supplied business identifiers
        # in subject headers of rejected/clarified replies.
        safe_subject = "Inquiry"
    draft = (
        f"To: {greeting}\n"
        f"Subject: Re: {safe_subject}\n\n"
        f"{body}\n\n"
        f"Regards,\nIndustrial Customer Support"
    )
    coverage = validate_response_coverage(
        text=body,
        outcome=outcome,
        partial_failures=tuple(partial_failures),
        unverified_commit=unverified_commit,
        channel="email",
    )
    completeness: Literal["complete", "partial", "incomplete", "not_applicable"] = (
        "partial"
        if outcome == "partial"
        else "incomplete"
        if unverified_commit or not coverage.complete
        else "complete"
    )
    return RenderedResponse(
        channel="email",
        outcome=outcome,
        completeness_status=completeness,
        transaction_status=tx_status,
        answer=body,
        email_body=draft,
        coverage=coverage,
    )
