"""Only registered handlers can run. No caller-provided SQL, code or identity."""

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar, get_type_hints
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from . import commands as c
from . import models as m
from . import queries as q
from . import schemas as s
from .db import engine
from .errors import Rejected

logger = logging.getLogger("industrial.tools")
T = TypeVar("T")


class Result(s.Contract, Generic[T]):
    execution_id: str
    data: T | None = None
    error: s.Error | None = None
    replayed: bool = False
    attempts: int = 0


@dataclass(frozen=True)
class Tool:
    handler: Callable
    permission: str
    path: str
    timeout_ms: int = 5000
    attempts: int = 3

    @property
    def name(self):
        return self.handler.__name__

    @property
    def write(self):
        return self.permission != "read"

    @property
    def input(self):
        return get_type_hints(self.handler)["q"]

    @property
    def output(self):
        return get_type_hints(self.handler)["return"]

    def describe(self):
        return {
            "name": self.name,
            "description": self.handler.__doc__,
            "access": "write" if self.write else "read",
            "permissions": [self.permission],
            "timeout_ms": self.timeout_ms,
            "retry": {
                "max_attempts": self.attempts,
                "policy": "transient_only",
                "backoff_ms": [50, 100],
            },
            "input": self.input.model_json_schema(),
            "output": Result[self.output].model_json_schema(mode="serialization"),
            "method": "POST" if self.write else "GET",
            "path": self.path,
        }


TOOLS = {}
for fn, path in [
    (q.resolve_master_name, "records/master-name"),
    (q.resolve_po_party, "records/po-party"),
    (q.order_portfolio, "records/order-portfolio"),
    (q.query_relational, "records/query"),
    (q.get_customer, "customers/lookup"),
    (q.search_customers, "customers/search"),
    (q.get_part, "parts/lookup"),
    (q.search_parts, "parts/search"),
    (q.check_inventory, "inventory"),
    (q.get_order_status, "orders/status"),
    (q.get_customer_orders, "customers/orders"),
    (q.get_order_lines, "orders/lines"),
    (q.get_delivery_date, "orders/delivery"),
    (q.get_shipment_status, "shipments/status"),
    (q.get_supplier_details, "suppliers/lookup"),
    (q.check_pending_purchase_orders, "purchases/pending"),
    (q.check_part_availability, "inventory/availability"),
    (q.check_order_fulfilment, "orders/fulfilment"),
    (q.check_order_inventory_sufficiency, "orders/inventory-sufficiency"),
    (q.list_business_records, "records/list"),
    (q.aggregate_business_records, "records/aggregate"),
    (q.get_customer_order_fulfilment, "customers/orders/fulfilment"),
    (q.list_production_orders, "production/orders"),
    (q.filter_production_orders, "production/orders/filter"),
    (q.count_production_orders, "production/orders/count"),
    (q.search_production_orders, "production/orders/search"),
    (c.create_order, "orders"),
    (c.amend_order, "orders/amend"),
    (c.cancel_order, "orders/cancel"),
    (c.reserve_inventory, "inventory/reserve"),
    (c.release_inventory, "inventory/release"),
]:
    permission = (
        "read"
        if fn.__module__ == q.__name__
        else ("stock:write" if path.startswith("inventory/") else "orders:write")
    )
    if fn.__name__ in TOOLS:
        raise RuntimeError("Duplicate tool definition")
    TOOLS[fn.__name__] = Tool(fn, permission, "/" + path)


def fingerprint(name, actor, request):
    data = request.model_dump(mode="json", exclude={"idempotency_key"})
    return hashlib.sha256(
        json.dumps([name, actor, data], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def record(
    db,
    run_id,
    role,
    name,
    start,
    attempt,
    error=None,
    replay=False,
    message_id=None,
    review=None,
):
    status = "failed" if error else ("replayed" if replay else "succeeded")
    agent = m.AgentRun(actor=role.actor, status=status, message_id=message_id)
    db.add(agent)
    db.flush()
    db.add(
        m.ToolRun(
            id=run_id,
            name=name,
            agent_id=agent.id,
            status=status,
            error_code=error.code if error else None,
            review_context=review,
            duration_ms=int((time.monotonic() - start) * 1000),
            attempts=attempt,
        )
    )
    db.flush()


def _execute(db, tool, request, role, run_id, start, attempt):
    postgres = db.get_bind().dialect.name == "postgresql"
    if postgres:
        if not tool.write:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        db.execute(
            text(
                "SELECT set_config('statement_timeout',:limit,true), set_config('transaction_timeout',:limit,true)"
            ),
            {"limit": str(tool.timeout_ms)},
        )
    db.info["audit"] = []
    result_type = Result[tool.output]
    if tool.write:
        key = request.idempotency_key
        digest = fingerprint(tool.name, role.actor, request)
        if postgres:
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": key},
            )
        prior = db.get(m.Idempotency, key)
        if prior:
            if prior.fingerprint != digest:
                raise Rejected(
                    "idempotency_conflict",
                    "Key was used for another request",
                    review=True,
                )
            record(db, run_id, role, tool.name, start, attempt, replay=True)
            return result_type(execution_id=run_id, data=prior.response, replayed=True)
    output = TypeAdapter(tool.output).validate_python(tool.handler(db, request))
    result = result_type(execution_id=run_id, data=output)
    email = getattr(request, "email", None)
    record(
        db,
        run_id,
        role,
        tool.name,
        start,
        attempt,
        message_id=email.message_id if email else None,
    )
    for entry in db.info["audit"]:
        entry.tool_run_id = run_id
        db.add(entry)
    if tool.write:
        db.add(
            m.Idempotency(
                key=key,
                tool_run_id=run_id,
                fingerprint=digest,
                response=result.model_dump(mode="json")["data"],
            )
        )
    return result


def database_error(exc):
    state = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if isinstance(exc, IntegrityError):
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        code = {
            "uq_customer_po": "duplicate_po",
            "incoming_emails_pkey": "duplicate_email",
        }.get(constraint, "constraint_conflict")
        return s.Error(
            code=code,
            message="Conflicting identifier or business constraint",
            human_review=True,
        )
    transient = (
        isinstance(exc, PoolTimeout)
        or (isinstance(exc, OperationalError) and not state)
        or state in ("40001", "40P01", "55P03", "57014", "25P04", "57P01")
        or (state and state.startswith("08"))
        or getattr(exc, "connection_invalidated", False)
    )
    return s.Error(
        code="transient_database" if transient else "database_error",
        message="Database request failed",
        retryable=bool(transient),
    )


def invoke(name, payload, role: s.Role, *, bind=None) -> Result:
    """Trusted boundary. Only the server supplies the principal and DB binding."""
    start = time.monotonic()
    run_id = str(uuid4())
    tool = TOOLS.get(name)
    attempt = 0
    if not tool:
        return Result(
            execution_id=run_id,
            error=s.Error(code="unknown_tool", message="Not registered"),
        )
    error = None
    request = None
    if tool.permission not in role.permissions:
        error = s.Error(code="forbidden", message="Missing permission")
    else:
        try:
            request = tool.input.model_validate(payload)
        except ValidationError as exc:
            error = s.Error(
                code="invalid_input",
                message="Request failed schema validation",
                human_review=tool.write,
                fields=tuple(
                    ".".join(map(str, item["loc"]))
                    for item in exc.errors(include_input=False)
                ),
            )
    if error is None:
        for attempt in range(1, tool.attempts + 1):
            if attempt > 1:
                # A dropped connection can hide a successful commit. Replays get a fresh audit ID.
                run_id = str(uuid4())
            try:
                with Session(bind or engine(), autoflush=False) as db, db.begin():
                    result = _execute(db, tool, request, role, run_id, start, attempt)
                logger.info(
                    "tool=%s execution=%s outcome=ok attempts=%d", name, run_id, attempt
                )
                return result.model_copy(update={"attempts": attempt})
            except Rejected as exc:
                error = exc.error
            except (DBAPIError, PoolTimeout) as exc:
                error = database_error(exc)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "handler_failure execution=%s type=%s", run_id, type(exc).__name__
                )
                error = s.Error(
                    code="internal_error", message="Tool could not complete"
                )
            if not error.retryable or attempt == tool.attempts:
                break
            time.sleep(0.05 * attempt)
    logger.warning(
        "tool=%s execution=%s error=%s attempts=%d", name, run_id, error.code, attempt
    )
    try:
        with Session(bind or engine()) as db, db.begin():
            review = None
            if error.human_review:
                # Keep approved references for review, never store raw rejected inputs.
                review = {"fields": list(error.fields)}
                if request is not None:
                    review.update(
                        request.model_dump(
                            mode="json",
                            include={
                                "customer_code",
                                "customer_po",
                                "part_code",
                                "order_id",
                                "lines",
                                "shipment_id",
                                "supplier_code",
                            },
                        )
                    )
            record(db, run_id, role, name, start, attempt, error, review=review)
    except Exception:  # noqa: BLE001
        logger.error("audit_unavailable execution=%s", run_id)
    return Result(execution_id=run_id, error=error, attempts=attempt)


def lookup_replay(name, payload, role: s.Role, *, bind=None) -> Result | None:
    """Return an exact prior write response without invoking its business handler.

    Signed approval endpoints use this before rechecking mutable state. That
    makes an exact repeated approval idempotent even after the first commit
    consumed stock or made its PO reference a duplicate.
    """
    tool = TOOLS.get(name)
    if not tool or not tool.write or tool.permission not in role.permissions:
        return None
    try:
        request = tool.input.model_validate(payload)
    except ValidationError:
        return None
    run_id = str(uuid4())
    started = time.monotonic()
    digest = fingerprint(tool.name, role.actor, request)
    with Session(bind or engine(), autoflush=False) as db, db.begin():
        prior = db.get(m.Idempotency, request.idempotency_key)
        if prior is None:
            return None
        if prior.fingerprint != digest:
            return Result(
                execution_id=run_id,
                error=s.Error(
                    code="idempotency_conflict",
                    message="Key was used for another request",
                    human_review=True,
                ),
            )
        record(db, run_id, role, tool.name, started, 1, replay=True)
        return Result[tool.output](
            execution_id=run_id,
            data=prior.response,
            replayed=True,
            attempts=1,
        )
