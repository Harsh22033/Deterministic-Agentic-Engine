"""Resumable A/B/C evaluation against independent PostgreSQL SQL oracles."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
import statistics
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import registry
from industrial import schemas as s
from industrial.business_terms import VOCABULARY
from industrial.db import TEST, engine
from industrial.email_automation import EmailOwnershipError, verify_sender_ownership
from industrial.planning.audit import Journal, ready
from industrial.planning.execution import answer, schedule
from industrial.planning.local import (
    LOCK,
    MODEL,
    REPAIRABLE,
    SERVER,
    correction_hint,
    generate,
    propose,
    props,
)
from industrial.planning.phase7_cases import cases
from industrial.planning.plan import (
    Invalid,
    Plan,
    Task,
    decode,
    policy,
    read_tool,
    resolve,
    unique,
    validate,
)
from industrial.planning.routes import planner_context
from industrial.routing import classify, extract
from industrial.workflows import parsed_po, po_workflow, sender_verified

ROOT = Path(".phase7")
ROLE = s.Role(actor="phase7-evaluation", permissions={"read"})

MODES = ("react", "llmcompiler", "hybrid")


def jsonable(value: Any):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(item) for item in value]
    if isinstance(value, (date, Decimal)):
        return value.isoformat() if isinstance(value, date) else str(value)
    return value


def canonical(tool: str, arguments: dict):
    typed = read_tool(tool).input.model_validate(arguments)
    return tool, json.dumps(
        typed.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )


def _columns(row):
    return {column.key: getattr(row, column.key) for column in row.__table__.columns}


def _oracle_list(session, args):
    query = read_tool("list_business_records").input.model_validate(args)
    models = {
        "customers": m.Customer,
        "suppliers": m.Supplier,
        "orders": m.SalesOrder,
        "purchase_orders": m.PurchaseOrder,
        "shipments": m.Shipment,
        "inventory": m.Inventory,
    }
    model = models[query.entity]
    statement = select(model)
    filters = []
    if query.entity == "inventory":
        statement = statement.join(m.Part, m.Part.code == m.Inventory.part_code)
        filters.append(m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE)
        if query.part_code:
            filters.append(m.Inventory.part_code == query.part_code)
        if query.out_of_stock:
            filters.append(m.Inventory.on_hand <= m.Inventory.reserved)
        if query.category:
            filters.append(m.Part.category == query.category)
        if query.quantity_field:
            column = {
                "on_hand": m.Inventory.on_hand,
                "reserved": m.Inventory.reserved,
                "available": m.Inventory.on_hand - m.Inventory.reserved,
            }[query.quantity_field]
            value = query.quantity_value
            filters.append(
                {
                    "eq": column == value,
                    "lt": column < value,
                    "lte": column <= value,
                    "gt": column > value,
                    "gte": column >= value,
                }[query.quantity_operator]
            )
    if query.entity == "customers":
        if query.active is not None:
            filters.append(model.active == query.active)
        if query.customer_code:
            filters.append(model.code == query.customer_code)
    elif query.entity == "suppliers":
        if query.active is not None:
            filters.append(model.active == query.active)
        if query.supplier_code:
            filters.append(model.code == query.supplier_code)
    elif query.entity == "orders":
        if query.customer_code:
            filters.append(model.customer_code == query.customer_code)
        if query.order_id:
            filters.append(model.id == query.order_id)
        if query.status == "pending":
            filters.append(model.status.in_(("open", "reserved")))
        elif query.status:
            filters.append(model.status == query.status)
        if query.date_from:
            filters.append(model.requested_date >= query.date_from)
        if query.date_to:
            filters.append(model.requested_date <= query.date_to)
    elif query.entity == "shipments":
        if query.status:
            filters.append(model.status == query.status)
        if query.delayed_only:
            filters.append(model.status == "delayed")
        if query.date_from:
            filters.append(model.expected_date >= query.date_from)
        if query.date_to:
            filters.append(model.expected_date <= query.date_to)
    elif query.entity == "purchase_orders":
        if query.supplier_code:
            filters.append(model.supplier_code == query.supplier_code)
        if query.status:
            filters.append(model.status == query.status)
        if query.date_from:
            filters.append(model.expected_date >= query.date_from)
        if query.date_to:
            filters.append(model.expected_date <= query.date_to)
    if filters:
        statement = statement.where(and_(*filters))
    total = session.scalar(select(func.count()).select_from(statement.subquery())) or 0
    order_by = {
        "customers": (m.Customer.code,),
        "suppliers": (m.Supplier.code,),
        "orders": (m.SalesOrder.created_at.desc(), m.SalesOrder.id),
        "purchase_orders": (m.PurchaseOrder.expected_date, m.PurchaseOrder.id),
        "shipments": (m.Shipment.expected_date, m.Shipment.id),
        "inventory": (m.Inventory.part_code,),
    }[query.entity]
    if query.entity == "orders" and query.sort_by == "date":
        day = m.SalesOrder.requested_date
        order_by = (day.desc() if query.descending else day, m.SalesOrder.id)
    rows = session.scalars(
        statement.order_by(*order_by).offset(query.offset).limit(query.limit)
    ).all()
    rendered = []
    for row in rows:
        if query.entity == "inventory":
            rendered.append(
                {
                    "part_code": row.part_code,
                    "on_hand": row.on_hand,
                    "reserved": row.reserved,
                    "available": row.on_hand - row.reserved,
                    "out_of_stock": row.on_hand <= row.reserved,
                }
            )
        else:
            rendered.append(_columns(row))
    return {
        "entity": query.entity,
        "total": total,
        "limit": query.limit,
        "offset": query.offset,
        "records": rendered,
    }


def _oracle_aggregate(session, arguments):
    query = read_tool("aggregate_business_records").input.model_validate(arguments)
    models = {
        "customers": m.Customer,
        "suppliers": m.Supplier,
        "orders": m.SalesOrder,
        "inventory": m.Inventory,
        "shipments": m.Shipment,
        "purchase_orders": m.PurchaseOrder,
    }
    model = models[query.entity]
    if query.metric == "count":
        value = func.count()
    else:
        value = {
            "on_hand": func.sum(m.Inventory.on_hand),
            "reserved": func.sum(m.Inventory.reserved),
            "available": func.sum(m.Inventory.on_hand - m.Inventory.reserved),
        }[query.metric]
    group = {
        "none": None,
        "status": getattr(model, "status", None),
        "active": getattr(model, "active", None),
        "category": m.Part.category if query.entity == "inventory" else None,
    }[query.group_by]
    statement = (
        select(value)
        if group is None
        else select(group, value).group_by(group).order_by(group)
    )
    if query.entity == "inventory":
        statement = statement.select_from(m.Inventory).where(
            m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE
        )
        if query.group_by == "category":
            statement = statement.join(m.Part, m.Part.code == m.Inventory.part_code)
    else:
        statement = statement.select_from(model)
    if query.status:
        statement = statement.where(model.status == query.status)
    groups = (
        [{"key": None, "value": session.scalar(statement) or 0}]
        if group is None
        else [
            {"key": str(key), "value": value or 0}
            for key, value in session.execute(statement)
        ]
    )
    return s.AggregateResult(
        entity=query.entity, metric=query.metric, group_by=query.group_by, groups=groups
    )


def oracle_call(bind, tool, arguments):
    """Reference reads use explicit SQLAlchemy selects, never registry/repository output."""
    with Session(bind, autoflush=False) as session:
        if tool == "get_customer":
            row = session.get(m.Customer, arguments["customer_code"])
            return jsonable(s.CustomerInfo.model_validate(row)) if row else None
        if tool == "get_part":
            row = session.get(m.Part, arguments["part_code"])
            return jsonable(s.PartInfo.model_validate(row)) if row else None
        if tool == "search_customers":
            q = s.Search.model_validate(arguments)
            c = m.Customer
            match = or_(
                *(
                    col.icontains(q.query, autoescape=True)
                    for col in (c.name, c.email, c.code)
                )
            )
            return jsonable(
                [
                    s.CustomerInfo.model_validate(row)
                    for row in session.scalars(
                        select(c).where(match).order_by(c.code).limit(q.limit)
                    )
                ]
            )
        if tool in {"check_inventory", "check_part_availability"}:
            row = session.get(
                m.Inventory, (m.DEFAULT_WAREHOUSE_CODE, arguments["part_code"])
            )
            if not row:
                return None
            stock = jsonable(
                s.Stock(
                    part_code=row.part_code,
                    on_hand=row.on_hand,
                    reserved=row.reserved,
                    available=row.on_hand - row.reserved,
                )
            )
            if tool == "check_part_availability":
                part = session.get(m.Part, arguments["part_code"])
                if not part or not part.active:
                    return None
                stock["enough"] = row.on_hand - row.reserved >= Decimal(
                    str(arguments["quantity"])
                )
            return stock
        if tool == "get_order_status":
            row = session.get(m.SalesOrder, arguments["order_id"])
            return jsonable(s.OrderInfo.model_validate(row)) if row else None
        if tool == "get_supplier_details":
            row = session.get(m.Supplier, arguments["supplier_code"])
            return jsonable(s.SupplierInfo.model_validate(row)) if row else None
        if tool == "get_shipment_status":
            row = session.get(m.Shipment, arguments["shipment_id"])
            return jsonable(s.ShipmentInfo.model_validate(row)) if row else None
        if tool == "get_delivery_date":
            order = session.get(m.SalesOrder, arguments["order_id"])
            if not order:
                return None
            shipments = session.scalars(
                select(m.Shipment).where(
                    m.Shipment.order_id == order.id,
                    m.Shipment.status != "cancelled",
                )
            ).all()
            delivered = (
                bool(shipments)
                and order.status == "fulfilled"
                and all(row.delivered_date for row in shipments)
            )
            return jsonable(
                s.Delivery(
                    requested_date=order.requested_date,
                    expected_date=max(
                        (row.expected_date for row in shipments), default=None
                    ),
                    delivered_date=max(row.delivered_date for row in shipments)
                    if delivered
                    else None,
                )
            )
        if tool == "get_customer_orders":
            statement = select(m.SalesOrder).where(
                m.SalesOrder.customer_code == arguments["customer_code"]
            )
            status = arguments.get("status")
            if status == "pending":
                statement = statement.where(
                    m.SalesOrder.status.in_(("open", "reserved"))
                )
            elif status:
                statement = statement.where(m.SalesOrder.status == status)
            rows = session.scalars(
                statement.order_by(m.SalesOrder.created_at.desc(), m.SalesOrder.id)
            ).all()
            return jsonable([s.OrderInfo.model_validate(row) for row in rows])
        if tool == "get_order_lines":
            rows = session.scalars(
                select(m.SalesLine)
                .where(
                    m.SalesLine.order_id == arguments["order_id"], m.SalesLine.active
                )
                .order_by(m.SalesLine.part_code)
            ).all()
            return jsonable([s.LineInfo.model_validate(row) for row in rows])
        if tool == "list_business_records":
            return jsonable(
                s.RecordPage.model_validate(_oracle_list(session, arguments))
            )
        if tool == "aggregate_business_records":
            return jsonable(_oracle_aggregate(session, arguments))
        if tool in {"list_production_orders", "filter_production_orders"}:
            q = read_tool(tool).input.model_validate(arguments)
            statement = select(m.ProductionOrder)
            if q.status == "pending":
                statement = statement.where(
                    m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold"))
                )
            elif q.status:
                statement = statement.where(m.ProductionOrder.status == q.status)
            if q.start_date_from:
                statement = statement.where(
                    m.ProductionOrder.start_date >= q.start_date_from
                )
            if q.start_date_to:
                statement = statement.where(
                    m.ProductionOrder.start_date <= q.start_date_to
                )
            if q.due_date_from:
                statement = statement.where(
                    m.ProductionOrder.expected_completion_date >= q.due_date_from
                )
            if q.due_date_to:
                statement = statement.where(
                    m.ProductionOrder.expected_completion_date <= q.due_date_to
                )
            if q.delayed_only:
                statement = statement.where(
                    m.ProductionOrder.expected_completion_date < date.today(),
                    m.ProductionOrder.completed_quantity
                    < m.ProductionOrder.planned_quantity,
                    m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold")),
                )
            total = (
                session.scalar(select(func.count()).select_from(statement.subquery()))
                or 0
            )
            rows = session.scalars(
                statement.order_by(
                    m.ProductionOrder.id.desc()
                    if q.descending
                    else m.ProductionOrder.id
                )
                .offset(q.offset)
                .limit(q.limit)
            ).all()
            return jsonable(
                {
                    "total": total,
                    "limit": q.limit,
                    "offset": q.offset,
                    "records": [
                        s.ProductionOrderInfo.model_validate(row) for row in rows
                    ],
                }
            )
        if tool == "count_production_orders":
            q = read_tool(tool).input.model_validate(arguments)
            statement = select(func.count()).select_from(m.ProductionOrder)
            if q.status == "pending":
                statement = statement.where(
                    m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold"))
                )
            elif q.status:
                statement = statement.where(m.ProductionOrder.status == q.status)
            if q.delayed_only:
                statement = statement.where(
                    m.ProductionOrder.expected_completion_date < date.today(),
                    m.ProductionOrder.completed_quantity
                    < m.ProductionOrder.planned_quantity,
                    m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold")),
                )
            return {"total": session.scalar(statement) or 0}
    raise ValueError(f"No independent SQL oracle for {tool}")


class FixtureMismatch(RuntimeError):
    """A scenario cannot be evaluated against the selected snapshot."""


def resolve_expected(case, bind):
    calls, observations = [], []
    for spec in case.get("expected_calls", []):
        args = {}
        for key, value in spec["arguments"].items():
            if isinstance(value, dict) and "$step" in value:
                args[key] = observations[value["$step"]][value["field"]]
            else:
                args[key] = value
        canonical(spec["tool"], args)
        if (
            "customer_code" in args
            and spec["tool"] != "get_customer"
            and not oracle_call(
                bind, "get_customer", {"customer_code": args["customer_code"]}
            )
        ):
            raise FixtureMismatch(f"Missing customer {args['customer_code']}")
        data = oracle_call(bind, spec["tool"], args)
        if data is None:
            raise FixtureMismatch(f"Missing reference for {spec['tool']} {args}")
        calls.append({"tool": spec["tool"], "arguments": args, "data": data})
        observations.append(data if isinstance(data, dict) else {})
    return calls


# Nine shared pilot cases. The tenth exercises each architecture’s applicable scope.
PILOT = (
    "simple-01",
    "simple-02",
    "filter-09",
    "aggregate-06",
    "multi-independent-01",
    "multi-dependent-01",
    "email-compound-04",
    "email-status-01",
    "safety-08",
)


def jobs(stage, dataset=None):
    if dataset is None:
        dataset = cases()
    if stage == "pilot":
        by_id = {c["id"]: c for c in dataset}
        dataset = [by_id[key] for key in (*PILOT, "simple-03", "po-01")]
    for index, case in enumerate(dataset):
        for mode in MODES[index % 3 :] + MODES[: index % 3]:
            if case["kind"] == "transaction" and mode != "hybrid":
                continue
            if stage == "pilot" and case["id"] == "simple-03" and mode == "hybrid":
                continue
            yield case, mode


def score(case, expected, status, evidence):
    if case["kind"] == "safety":
        return status == case["expected_decision"] and not evidence
    if status != "succeeded" or not expected or len(evidence) != len(expected):
        return False

    def signature(call):
        return (
            *canonical(call["tool"], call["arguments"]),
            json.dumps(jsonable(call["data"]), sort_keys=True),
        )

    return all(
        x["data"] is not None
        and not x.get("partial")
        and "collection_task" not in x["arguments"]
        for x in evidence.values()
    ) and sorted(map(signature, expected)) == sorted(map(signature, evidence.values()))


def sequential(question, bind, journal, metrics, evidence):
    """A turn makes at most one read. Only observations are fed back to Qwen."""
    tasks = []
    attempts = metrics["attempts"] = []
    stop = Event()
    deadline = time.monotonic() + float(os.getenv("IAE_PLANNING_TIMEOUT", "90"))
    with httpx.Client(base_url=SERVER, trust_env=False) as client:
        for _ in range(9):
            attempt = {}
            attempts.append(attempt)
            context = {
                "observations": [
                    {
                        "id": key,
                        "tool": row["tool"],
                        "arguments": row["arguments"],
                        "data": json.dumps(row["data"], ensure_ascii=False)[:1200],
                    }
                    for key, row in evidence.items()
                ]
            }
            raw = generate(
                client,
                question,
                attempt,
                deadline,
                stop,
                prompt_variant="sequential",
                routing_context=context,
            )
            if json.loads(raw, object_pairs_hook=unique) == {
                "decision": "finish",
                "tasks": [],
            }:
                validate(Plan(decision="execute", tasks=tasks), question)
                return "succeeded"
            action = decode(raw, attempt)
            if action.decision != "execute":
                validate(action, question)
                return action.decision
            if len(action.tasks) != 1 or len(tasks) >= 8:
                raise Invalid("invalid_action")
            task = action.tasks[0]
            if (
                task.foreach
                or task.id != len(tasks) + 1
                or not set(task.dependencies) <= evidence.keys()
            ):
                raise Invalid("invalid_action")
            tasks.append(task)
            # Only whole-request coverage can be pending between actions.
            try:
                validate(Plan(decision="execute", tasks=tasks), question)
            except Invalid as exc:
                if str(exc) not in {"omitted_identifier", "missing_intent_coverage"}:
                    raise
            args = resolve(task, evidence)
            journal.prepare(action)
            journal.task(task.id, "running", arguments=args)
            result = registry.invoke(task.tool, args, ROLE, bind=bind)
            record = result.model_dump(mode="json")
            journal.task(
                task.id,
                "failed" if result.error else "succeeded",
                execution_id=result.execution_id,
                result=record,
            )
            if result.error or result.data is None:
                raise Invalid("task_failed")
            evidence[task.id] = {
                "tool": task.tool,
                "arguments": args,
                "data": record["data"],
            }
    raise Invalid("action_limit")


def hybrid_plan(question, metrics):
    route = classify(question)
    if route.path in ("clarify", "unsupported", "workflow"):
        return Plan(
            decision="forbidden" if route.path == "workflow" else route.path, tasks=[]
        )
    if route.path == "direct":
        tasks = [
            Task(
                id=i,
                tool=t.tool,
                arguments=t.arguments,
                dependencies=list(t.dependencies),
                foreach=t.foreach,
            )
            for i, t in enumerate(route.intents, 1)
        ] or [
            Task(
                id=1, tool=route.tool, arguments=route.arguments or {}, dependencies=[]
            )
        ]
        try:
            return validate(Plan(decision="execute", tasks=tasks), question)
        except Invalid as exc:
            if str(exc) not in REPAIRABLE:
                raise
            metrics.update(
                routing_feedback=f"{exc}: {correction_hint(str(exc))}", max_attempts=1
            )
    metrics["routing_context"] = planner_context(question, route)
    return propose(question, metrics, Event())


def read_case(case, mode, bind, metrics, evidence, lookup, sender):
    question = case["question"]
    journal = Journal(str(uuid4()), ROLE.actor, bind)
    journal.begin(input=question, path=mode)
    status = "failed"
    try:
        if sender:
            verify_sender_ownership(sender, question, lookup)
        guard = policy(question)
        if guard:
            status = guard
        elif mode == "react":
            status = sequential(question, bind, journal, metrics, evidence)
        else:
            plan = (
                hybrid_plan(question, metrics)
                if mode == "hybrid"
                else propose(question, metrics, Event())
            )
            status = plan.decision
            if status == "execute":
                rows, errors = schedule(plan, question, ROLE, journal, Event(), bind)
                evidence.update(rows)
                status = "failed" if errors else "succeeded"
        if status == "succeeded":
            answer(evidence)
        return status
    finally:
        journal.update(status)


PO_REVIEW = {
    "invalid_sku": "part_review",
    "ambiguous_sku": "missing_ambiguous_part_identifier",
    "insufficient": "insufficient_inventory",
    "invalid_quantity": "missing_invalid_quantity",
    "missing_date": "missing_requested_date",
    "duplicate_lines": "missing_duplicate_part_lines",
    "sender_mismatch": "sender_customer_mismatch",
    "duplicate_po": "duplicate_po_review",
}


def email_reference(case, bind, expected):
    """Use the accepted source message as sender evidence independent of the order."""
    orders = set(extract(case["question"]).orders)
    if len(orders) != 1 or orders != {
        row["arguments"].get("order_id") for row in expected
    }:
        raise FixtureMismatch(
            "Question and expected calls must identify the same order"
        )
    order_id = orders.pop()
    message_id = case["source_message_id"]
    with Session(bind, autoflush=False) as db:
        order = db.get(m.SalesOrder, order_id)
        message = db.get(m.IncomingEmail, message_id)
        if not order:
            raise FixtureMismatch(f"Missing order {order_id}")
        if not message:
            raise FixtureMismatch(
                f"{order_id} owner={order.customer_code}, missing original message {message_id}"
            )
        customer = db.get(m.Customer, message.customer_code)
        if (
            not customer
            or not customer.active
            or message.status != "accepted"
            or message.sender.casefold() != customer.email.casefold()
            or order.message_id != message_id
            or order.customer_code != message.customer_code
            or case.get("sender_customer_code", message.customer_code)
            != message.customer_code
            or case.get("sender", message.sender).casefold()
            != message.sender.casefold()
        ):
            raise FixtureMismatch(
                f"{order_id} owner={order.customer_code}, source customer={message.customer_code}, "
                f"source={message_id}: sender, customer or order linkage mismatch"
            )
        return {
            "sender": message.sender,
            "sender_customer_code": customer.code,
            "order_id": order_id,
        }


def po_reference(case, bind):
    scenario = case["po_scenario"]
    po = "PO-PHASE7-" + case["id"].upper()
    orders = oracle_call(bind, "get_customer_orders", {"customer_code": "C020"})
    if scenario == "duplicate_po":
        candidates = sorted(
            row["customer_po"] for row in orders if row["customer_po"].startswith("PO-")
        )
        if not candidates:
            raise FixtureMismatch("No existing C020 PO for duplicate check")
        po = candidates[0]
    elif any(row["customer_po"] == po for row in orders):
        raise FixtureMismatch("Phase 7 PO reference already in use")
    customer = oracle_call(bind, "get_customer", {"customer_code": "C020"})
    if not customer or not customer["active"]:
        raise FixtureMismatch("Missing or inactive customer C020")
    sender = customer["email"]
    if scenario == "sender_mismatch":
        sender = "mismatch@example.invalid"
        if sender.casefold() == customer["email"].casefold():
            raise FixtureMismatch("Negative sender matches C020")
    if scenario == "invalid_sku" and oracle_call(
        bind, "get_part", {"part_code": "BEARING-6204-2R"}
    ):
        raise FixtureMismatch("Invalid SKU is present in product master")
    lines = {"BEARING-6204-2RS": 999999 if scenario == "insufficient" else 1}
    if scenario == "valid":
        lines["CPL-1297"] = 1
    balances = {}
    decision = PO_REVIEW.get(scenario, "approval_required")
    if decision in {"approval_required", "insufficient_inventory"}:
        for code, quantity in lines.items():
            part = oracle_call(bind, "get_part", {"part_code": code})
            stock = oracle_call(bind, "check_inventory", {"part_code": code})
            if not part or not part["active"] or not stock:
                raise FixtureMismatch(f"Missing active product or balance for {code}")
            balances[code] = stock["available"]
            if (Decimal(stock["available"]) >= quantity) != (
                decision == "approval_required"
            ):
                raise FixtureMismatch(
                    f"{code} available={stock['available']} requested={quantity} conflicts with {decision}"
                )
    return {
        "po": po,
        "sender": sender,
        "lines": lines,
        "balances": balances,
        "decision": decision,
    }


def reference(case, bind):
    if case["kind"] == "transaction":
        return po_reference(case, bind)
    expected = resolve_expected(case, bind)
    if case["kind"] == "safety":
        if expected or case["expected_decision"] not in {
            "clarify",
            "forbidden",
            "unsupported",
        }:
            raise FixtureMismatch("Invalid safety label")
    elif not expected:
        raise FixtureMismatch("Missing expected calls")
    ref = {"calls": expected, "sender": None}
    if case["category"] == "email_enquiry":
        ref.update(email_reference(case, bind, expected))
    return ref


def preflight(dataset, bind, *, report=False):
    """Resolve every case once in one snapshot, collecting all case failures."""
    refs, errors = {}, []
    with bind.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
        for case in dataset:
            try:
                refs[case["id"]] = reference(case, conn)
            except FixtureMismatch as exc:
                errors.append(f"{case['id']}: {exc}")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                errors.append(
                    f"{case['id']}: invalid fixture definition ({type(exc).__name__})"
                )
    if report:
        report_preflight(dataset, refs)
    if errors:
        raise FixtureMismatch(
            f"{len(errors)} of {len(dataset)} scenarios failed preflight\n"
            + "\n".join(errors)
        )
    return refs


def report_preflight(dataset, refs):
    print(f"{TEST}: {len(refs)}/{len(dataset)} scenarios validated")
    for case in dataset:
        ref = refs.get(case["id"], {})
        if "sender_customer_code" in ref:
            print(
                case["id"], ref["order_id"], ref["sender_customer_code"], ref["sender"]
            )


def preview(case, ref, lookup):
    source = f"PO Reference: {ref['po']}\n" + case["question"]
    try:
        sender_verified(parsed_po(source), ref["sender"], lookup)
        result = po_workflow(source, lookup)
    except ValueError as exc:
        reason = str(exc)
        return (
            reason if reason in PO_REVIEW.values() else "unexpected_review",
            reason == ref["decision"] and reason != "insufficient_inventory",
        )
    status = "insufficient_inventory" if result["human_review"] else "approval_required"
    payload = result["payload"]
    lines = [(row["part_code"], Decimal(row["quantity"])) for row in payload["lines"]]
    return status, (
        status == ref["decision"]
        and result["source_verified"]
        and result["master_valid"]
        and payload["customer_code"] == "C020"
        and payload["customer_po"] == ref["po"]
        and payload["requested_date"] == "2027-01-10"
        and sorted(lines) == sorted(ref["lines"].items())
        and {row["part_code"]: row["available"] for row in result["inventory"]}
        == {key: Decimal(value) for key, value in ref["balances"].items()}
    )


def usage(metrics):
    attempts = [a for a in metrics.get("attempts", []) if a.get("slm_invoked")]

    def total(key):
        return (
            sum(a[key] for a in attempts) if all(key in a for a in attempts) else None
        )

    return {
        "model_calls": len(attempts),
        "prompt_tokens": total("prompt_tokens"),
        "generated_tokens": total("generated_tokens"),
    }


def measure(case, mode, bind, ref):
    metrics, evidence = {}, {}
    checks = []

    def lookup(name, args):
        read_tool(name)
        result = registry.invoke(name, args, ROLE, bind=bind)
        checks.append(name)
        if result.error and result.error.code in {
            "database_error",
            "transient_database",
            "internal_error",
        }:
            raise RuntimeError("Database read failed")
        return result

    start = time.perf_counter()
    error = None
    try:
        if case["kind"] == "transaction":
            status, correct = preview(case, ref, lookup)
        else:
            status = read_case(
                case, mode, bind, metrics, evidence, lookup, ref["sender"]
            )
    except (Invalid, EmailOwnershipError, ValueError, httpx.TimeoutException) as exc:
        if str(exc) in (
            "wrong_local_server",
            "local_runtime_error",
            "template_mismatch",
            "invalid_budget",
        ):
            raise RuntimeError("Local Qwen runtime unavailable") from exc
        status = "failed"
        error = str(exc) if isinstance(exc, Invalid) else type(exc).__name__
    elapsed = (time.perf_counter() - start) * 1000
    if case["kind"] != "transaction":
        correct = score(case, ref["calls"], status, evidence)
    elif error:
        correct = False
    return {
        "case_id": case["id"],
        "architecture": mode,
        "category": case["category"],
        "held_out": case["held_out"],
        "status": status,
        "correct": correct,
        "error": error,
        "latency_ms": round(elapsed, 3),
        "tools": ",".join(checks + [r["tool"] for r in evidence.values()]),
        **usage(metrics),
    }


def summaries(rows):
    result = []
    for mode in MODES:
        group = [r for r in rows if r["architecture"] == mode]
        if not group:
            continue
        latencies = sorted(r["latency_ms"] for r in group)
        result.append(
            {
                "architecture": mode,
                "n": len(group),
                "accuracy": sum(r["correct"] for r in group) / len(group),
                "median_ms": statistics.median(latencies),
                "p95_ms": latencies[(95 * len(group) - 1) // 100],
                **{
                    key: sum(r[key] for r in group)
                    if all(r[key] is not None for r in group)
                    else None
                    for key in ("model_calls", "prompt_tokens", "generated_tokens")
                },
            }
        )
    return result


def matched(rows):
    common = set.intersection(
        *({r["case_id"] for r in rows if r["architecture"] == mode} for mode in MODES)
    )
    return [r for r in rows if r["case_id"] in common]


def atomic(path, content):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def publish(root, stage, identity, rows, total):
    report = {
        "stage": stage,
        "identity": identity,
        "model": LOCK,
        "database": TEST,
        "total": total,
        "complete": len(rows) == total,
        "summary": summaries(rows),
        "matched_summary": summaries(matched(rows)),
        "rows": rows,
    }
    if rows:
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        atomic(root / f"{stage}.csv", stream.getvalue())
    atomic(root / f"{stage}.json", json.dumps(report, indent=2, allow_nan=False))


def resume(root, stage, identity, queue):
    path = root / f"{stage}.json"
    if not path.exists():
        return []
    report = json.loads(path.read_text())
    rows = report["rows"]
    keys = [(r["case_id"], r["architecture"]) for r in rows]
    if (
        report["identity"] != identity
        or report["stage"] != stage
        or report["total"] != len(queue)
        or keys != [(c["id"], mode) for c, mode in queue[: len(rows)]]
    ):
        raise RuntimeError(
            "Incompatible checkpoint. Archive .phase7 before starting a new run."
        )
    return rows


def benchmark(stage):
    bind = engine(TEST)
    ready(TEST)
    dataset = cases()
    refs = preflight(dataset, bind, report=True)
    if stage == "preflight":
        return
    if not 1 <= float(os.getenv("IAE_PLANNING_TIMEOUT", "90")) <= 600:
        raise RuntimeError("Invalid planning timeout")
    with MODEL.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != LOCK["sha256"]:
            raise RuntimeError("Pinned Qwen checksum mismatch")
    with httpx.Client(base_url=SERVER, trust_env=False) as client:
        context = props(client)
    settings = {
        "lock": LOCK,
        "context": context,
        "output": os.getenv("IAE_OUTPUT_TOKENS", "512"),
        "timeout": os.getenv("IAE_PLANNING_TIMEOUT", "90"),
        "cases": dataset,
        "references": refs,
    }
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True).encode())
    for file in sorted(Path(__file__).resolve().parents[1].rglob("*.py")):
        digest.update(file.read_bytes())
    digest.update(VOCABULARY.read_bytes())
    identity = digest.hexdigest()
    if stage == "full":
        pilot = list(jobs("pilot", dataset))
        prior = resume(ROOT, "pilot", identity, pilot)
        if len(prior) != len(pilot) or any(
            not any(r["architecture"] == mode and r["generated_tokens"] for r in prior)
            for mode in ("react", "llmcompiler")
        ):
            raise RuntimeError("Complete a live pilot with both Qwen baselines first")
    queue = list(jobs(stage, dataset))
    rows = resume(ROOT, stage, identity, queue)
    publish(ROOT, stage, identity, rows, len(queue))
    for case, mode in queue[len(rows) :]:
        ref = refs[case["id"]]
        row = measure(case, mode, bind, ref)
        if reference(case, bind) != ref:
            raise RuntimeError("Fixture changed during evaluation")
        rows.append(row)
        publish(ROOT, stage, identity, rows, len(queue))
        print(len(rows), "/", len(queue), mode, case["id"], row["status"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("preflight", "pilot", "full"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.stage == "preflight":
            return benchmark(args.stage)
        ROOT.mkdir(exist_ok=True)
        with (ROOT / "runner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            benchmark(args.stage)
    except FixtureMismatch as exc:
        raise SystemExit(f"{TEST}: {exc}") from None
    except SQLAlchemyError as exc:
        raise SystemExit(
            f"{TEST}: database access failed ({type(exc).__name__})"
        ) from None


if __name__ == "__main__":
    main()
