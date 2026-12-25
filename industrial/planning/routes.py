"""Authenticated single-process adapter. The model never supplies a principal."""

from decimal import Decimal
from threading import Event, Lock
from time import perf_counter
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from industrial import registry
from industrial.approval import (
    SigningSecretError,
    issue,
    require_signing_secret,
    verify,
)
from industrial.business_terms import MESSAGES
from industrial.db import secret
from industrial.email_automation import (
    IDENTITY_NOTICE,
    MULTIPLE_HELP,
    REFERENCE_HELP,
    EmailOwnershipError,
    classify_transaction_kind,
    compile_email_business_query,
    customer_order_reply,
    verify_sender_ownership,
)
from industrial.routing import (
    classify,
    classify_email,
    independent_party_and_stock,
    numeric_conditions,
    recognized_intents,
    status_expectations,
)
from industrial.schemas import Address, Contract, RecordQuery, Role
from industrial.workflows import (
    amend_parsed,
    amend_workflow,
    cancel_parsed,
    cancel_workflow,
    parsed_po,
    po_workflow,
    proposal,
    sender_verified,
    source_verified,
)

from .audit import Journal, ready
from .execution import run
from .local import candidate_tools, correction_hint, planner_url, props
from .plan import Invalid, Plan, validate


class PORequest(Contract):
    source: str = Field(min_length=20, max_length=100000)
    sender: Address | None = None
    run_id: UUID | None = None


class POApproval(PORequest):
    approval_token: str = Field(min_length=100, max_length=2048)


class WorkflowApproval(PORequest):
    approval_token: str = Field(min_length=100, max_length=2048)
    payload: dict


class EmailInquiry(Contract):
    sender: Address
    subject: str = Field(min_length=1, max_length=255)
    body: str = Field(max_length=100000)
    run_id: UUID | None = None


class Request(Contract):
    question: str = Field(min_length=1, max_length=1200, pattern=r"\S")
    run_id: UUID | None = None


class PageRequest(Contract):
    request_id: UUID
    query: RecordQuery


def entity_context(entities):
    return {
        "parts": list(entities.parts),
        "customers": list(entities.customers),
        "orders": list(entities.orders),
        "po_refs": list(entities.po_refs),
        "production_orders": list(entities.production_orders),
        "suppliers": list(entities.suppliers),
        "shipments": list(entities.shipments),
        "quantities": [str(value) for value in entities.quantities],
        "dates": [value.isoformat() for value in entities.dates],
        "invalid_dates": list(entities.invalid_dates),
    }


def planner_context(question, selected):
    from industrial.business_query import extract_semantic_requirements
    from industrial.domain_catalog import all_executable_paths
    from industrial.relational_query import catalog_summary

    intents = recognized_intents(question, selected.entities)
    candidates = sorted(candidate_tools(question))
    candidate_set = set(candidates)
    requirements = extract_semantic_requirements(question)
    context = {
        "operation": selected.operation,
        "entity": selected.entity,
        "scope": selected.scope,
        "entities": entity_context(selected.entities),
        "filters": selected.filters,
        "semantic_requirements": requirements.model_dump(mode="json"),
        "executable_relationships": [
            {"source": src, "target": tgt, "tool": tool}
            for src, tgt, tool in all_executable_paths()
            if tool in candidate_set
        ],
        "detected_constraints": {
            "statuses": {
                entity: sorted(values)
                for entity, values in status_expectations(question).items()
            },
            "numeric": [
                {"field": field, "operator": op, "value": str(value)}
                for field, op, value in numeric_conditions(question)
            ],
            "dates": [value.isoformat() for value in selected.entities.dates],
        },
        "detected_intents": [
            {"tool": i.tool, "arguments": i.arguments,
             "dependencies": list(i.dependencies), "foreach": i.foreach,
             "requested_output": list(i.requested_output)}
            for i in intents
        ],
        "authorized_candidates": candidates,
    }
    if "query_relational" in candidate_set:
        context["relational_catalog"] = {
            name: {
                "columns": sorted(spec["columns"]),
                "derived_metrics": sorted(spec["derived_metrics"]),
                "relationships": [r["target"] for r in spec["relationships"]],
            }
            for name, spec in catalog_summary()["business_entities"].items()
        }
    return context


def router(principal, *, read_bind=None, read_planner=None, observe_read=None):
    """Optional server-only read context for isolated acceptance runs."""
    def new_journal(uid, actor):
        return Journal(uid, actor) if read_bind is None else Journal(uid, actor, read_bind)

    def invoke_read(name, payload, role):
        if read_bind is None:
            return registry.invoke(name, payload, role)
        if registry.TOOLS[name].write or role.permissions != {"read"}:
            raise HTTPException(403, "Read-only context")
        result = registry.invoke(name, payload, role, bind=read_bind)
        if observe_read is not None:
            observe_read(name, payload, result)
        return result

    api = APIRouter(prefix="/agent")
    active = {}
    lock = Lock()

    def reader(role: Role = Depends(principal)):  # noqa: B008
        if "read" not in role.permissions:
            raise HTTPException(403, "Read access required")
        return Role(actor=role.actor, permissions={"read"})

    def submit(
        req, role, dry, prebuilt_plan=None, route_path=None, business_query=None,
        planning_context=None, planning_feedback=None, max_planner_attempts=None,
        allow_read_only_transaction_compound=False,
    ):
        uid = str(req.run_id or uuid4())
        stop = Event()
        with lock:
            if uid in active:
                raise HTTPException(409, "Choose an unused run ID")
            if len(active) >= 4:
                raise HTTPException(429, "Planner busy")
            active[uid] = (role.actor, stop)
        try:
            return run(
                req.question,
                role,
                run_id=uid,
                **({"bind": read_bind} if read_bind is not None else {}),
                **({"planner": read_planner} if read_planner is not None else {}),
                stop=stop,
                dry=dry,
                prebuilt_plan=prebuilt_plan,
                business_query=business_query,
                route_path=route_path,
                planning_context=planning_context,
                planning_feedback=planning_feedback,
                max_planner_attempts=max_planner_attempts,
                allow_read_only_transaction_compound=allow_read_only_transaction_compound,
            )
        except IntegrityError:
            raise HTTPException(409, "Choose an unused run ID") from None
        except (SQLAlchemyError, RuntimeError, ValueError):
            raise HTTPException(503, "Planner audit unavailable") from None
        finally:
            with lock:
                del active[uid]

    def save_response(req, role, uid, selected, path, answer_text, *, calls=(), status=None):
        new_journal(uid, role.actor).begin(
            input=req.question,
            intent={
                "intent": selected.intent,
                "operation": selected.operation,
                "entity": selected.entity,
                "scope": selected.scope,
                "entities": {
                    "parts": list(selected.entities.parts),
                    "customers": list(selected.entities.customers),
                    "orders": list(selected.entities.orders),
                    "po_refs": list(selected.entities.po_refs),
                    "production_orders": list(selected.entities.production_orders),
                    "suppliers": list(selected.entities.suppliers),
                    "shipments": list(selected.entities.shipments),
                    "quantities": [str(value) for value in selected.entities.quantities],
                    "dates": [value.isoformat() for value in selected.entities.dates],
                    "invalid_dates": list(selected.entities.invalid_dates),
                },
                "filters": selected.filters,
            },
            route={"path": path, "reason": selected.reason},
            candidate_tools=list(dict.fromkeys(call["tool"] for call in calls)),
            path=path,
            trace={
                "stages": [
                    {"id": "request", "label": "User query", "status": "succeeded"},
                    {"id": "classifier", "label": "Intent classifier", "status": "succeeded"},
                    {"id": "route", "label": "Selected route", "status": "succeeded"},
                    {"id": "planner", "label": "LLM planner not invoked", "status": "skipped"},
                    {"id": "answer", "label": "Response", "status": "succeeded"},
                ],
                "tool_calls": list(calls),
                "errors": None,
            },
        )
        new_journal(uid, role.actor).update(status or path, final_answer=answer_text, metrics={})
        return {
            "path": path,
            "status": status or path,
            "execution_id": uid,
            "request_id": uid,
            "intent": selected.intent,
            "operation": selected.operation,
            "entity": selected.entity,
            "workflow": selected.workflow,
            "answer": answer_text,
            "route_reason": selected.reason,
        }

    @api.post("/ask")
    def ask(req: Request, role: Role = Depends(reader)):  # noqa: B008
        if "read" not in role.permissions:
            raise HTTPException(403, "Read access required")
        selected = classify(req.question)
        uid = str(req.run_id or uuid4())
        # A cross-domain classification still requires planning. When all
        # references are already bound, use the same validated preflight
        # instead of asking the model to regenerate the typed arguments.
        bound = (
            selected.path == "planner"
            and selected.intent == "multi_intent"
            and independent_party_and_stock(req.question, selected.entities)
            and len(selected.intents) == 2 * len(selected.entities.orders) + len(selected.entities.parts)
            and all(i.arguments for i in selected.intents)
        )
        if selected.path == "direct" or bound:
            if bound:
                from dataclasses import replace
                selected = replace(selected, path="direct")
            tasks = [
                {
                    "id": task_id,
                    "tool": intent.tool,
                    "arguments": intent.arguments,
                    "dependencies": list(intent.dependencies),
                    **({"foreach": intent.foreach} if intent.foreach else {}),
                }
                for task_id, intent in enumerate(selected.intents, start=1)
            ] if selected.intents else [
                {"id": 1, "tool": selected.tool, "arguments": selected.arguments or {}, "dependencies": []}
            ]
            from industrial.business_query import (
                bind_reads,
                compile_query,
                interpret_query,
            )

            from .plan import Task

            required = [Task.model_validate(t, strict=True) for t in tasks]
            try:
                query = interpret_query(req.question, selected=selected)
                native = compile_query(query)
                plan = Plan.model_validate(native, strict=True) if native else None
            except (TypeError, ValueError, KeyError):
                plan = None
            # Preserve typed maps and filters beyond the native column vocabulary.
            if plan is None or plan.tasks != required:
                query = bind_reads(required, req.question)
                plan = Plan.model_validate(compile_query(query), strict=True)
            try:
                validate(plan, req.question)
            except Invalid as exc:
                from .local import REPAIRABLE

                if str(exc) not in REPAIRABLE:
                    raise HTTPException(422, "Read request could not be safely represented") from None
                context = planner_context(req.question, selected)
                fallback = submit(
                    req, role, False, route_path="llmcompiler",
                    planning_context=context,
                    planning_feedback=f"{exc}: {correction_hint(str(exc))}",
                    max_planner_attempts=1,
                )
                if fallback.get("error_code") == "planner_unavailable":
                    fallback["status"] = "unsupported"
                    fallback["answer"] = (
                        "This request could not be answered deterministically with complete semantic "
                        "coverage, and the local dynamic planner is currently unavailable."
                    )
                return fallback
            return submit(req, role, False, prebuilt_plan=plan, route_path="direct", business_query=query)
        if selected.path == "clarify":
            if selected.reason == "missing_stock_basis":
                filters = selected.filters
                comparison = {"lt": "below", "lte": "at most", "gt": "above", "gte": "at least"}
                condition = f"{comparison[filters['quantity_operator']]} {filters['quantity_value']}"
                return save_response(
                    req, role, uid, selected, "clarify",
                    f"For inventory {condition}, should I use available stock or on-hand stock? "
                    f"Try “available stock {condition}” or “on-hand stock {condition}”.",
                )
            return save_response(
                req, role, uid, selected, "clarify",
                MESSAGES.get(selected.reason, "Please provide the exact identifier, including any part suffix."),
            )
        if selected.path == "unsupported":
            return save_response(
                req, role, uid, selected, "unsupported",
                MESSAGES.get(selected.reason, "This request is outside the supported industrial business tools."),
            )
        if selected.path == "workflow":
            return save_response(
                req, role, uid, selected, "hamilton",
                "This transaction requires the fixed approval workflow. No transaction was executed.",
            )
        context = planner_context(req.question, selected)
        result = submit(
            req, role, False, route_path="llmcompiler", planning_context=context
        )
        if result.get("error_code") == "planner_unavailable":
            result["status"] = "unsupported"
            result["answer"] = (
                "This request could not be answered deterministically with complete semantic "
                "coverage, and the local dynamic planner is currently unavailable."
            )
        result["path"] = "planner"
        result["request_id"] = uid
        result["execution_id"] = uid
        result["intent"] = selected.intent
        result["operation"] = selected.operation
        result["entity"] = selected.entity
        result["scope"] = selected.scope
        return result

    def approval_signing_key() -> str:
        try:
            return require_signing_secret(
                secret,
                forbidden_keys=(
                    secret("OPERATOR_API_KEY"),
                    secret("READER_API_KEY"),
                    secret("OPERATOR_SECONDARY_API_KEY"),
                ),
            )
        except SigningSecretError:
            raise HTTPException(503, "Approval signing key is unavailable") from None

    @api.post("/email/inquiry")
    def email_inquiry(req: EmailInquiry, role: Role = Depends(reader)):  # noqa: B008
        """Verify supplied sender/customer/order relations before a read-only email inquiry."""
        question = f"{req.subject.strip()}\n{req.body.strip()}"
        if len(question) > 1200:
            raise HTTPException(422, "Email inquiry is too long for the agent request limit")
        selected = classify_email(req)
        uid = str(req.run_id or uuid4())
        calls = []

        def lookup(name, values):
            tool = registry.TOOLS.get(name)
            if tool is None or tool.write:
                raise EmailOwnershipError("ownership_tool_unavailable")
            try:
                payload = tool.input.model_validate(values)
            except ValueError as exc:
                raise EmailOwnershipError("invalid_reference") from exc
            result = invoke_read(name, payload, Role(actor=role.actor, permissions={"read"}))
            calls.append({"tool": name, "execution_id": getattr(result, "execution_id", None)})
            if result.error:
                raise EmailOwnershipError("ownership_data_unavailable")
            return result.data

        # A channel-specific clarification must never be reclassified as an
        # unrestricted Workspace request (including a dynamic tool plan).
        request = Request(question=question, run_id=uid)
        if selected.reason == "unclear_email":
            return save_response(
                request, role, uid, selected, "clarify", MESSAGES[selected.reason]
            )

        def scoped_reads(intents):
            order_tools = {
                "get_order_status",
                "get_delivery_date",
                "get_order_lines",
                "check_order_fulfilment",
            }
            return bool(verified_customer and intents) and all(
                (
                    intent.tool in order_tools
                    and set(intent.arguments) == {"order_id"}
                    and intent.arguments["order_id"] in selected.entities.orders
                )
                or (
                    intent.tool == "get_shipment_status"
                    and set(intent.arguments) == {"shipment_id"}
                    and intent.arguments["shipment_id"] in selected.entities.shipments
                )
                and not intent.dependencies
                and not intent.foreach
                for intent in intents
            )

        try:
            if selected.operation == "customer_order_inquiry":
                collected_evidence: list[dict] = []
                answer = customer_order_reply(
                    selected, req.sender, lookup, evidence_out=collected_evidence, question_text=question
                )
                response = save_response(
                    Request(question=question, run_id=req.run_id), role, uid, selected,
                    "direct", answer, calls=calls, status="succeeded",
                )
                response["evidence"] = {
                    str(idx): item for idx, item in enumerate(collected_evidence, start=1)
                }
                response.update(status="succeeded", email_identity_check=IDENTITY_NOTICE)
                return response

            verified_customer = verify_sender_ownership(
                req.sender,
                question,
                lookup,
                allow_new_po=(
                    selected.path == "workflow"
                    and classify_transaction_kind(question) == "create_order"
                ),
            )
            # Authorize the actual tasks, not the first domain mentioned in the request.
            # Do not pass any model-selected or unrestricted read to the workspace.
            if selected.path == "workflow":
                email_read_intents = recognized_intents(question, selected.entities)
                if not scoped_reads(email_read_intents):
                    email_read_intents = ()
            elif selected.path == "direct" and scoped_reads(selected.intents):
                email_read_intents = selected.intents
            elif selected.path == "clarify" and selected.reason in MESSAGES:
                return save_response(request, role, uid, selected, "clarify", MESSAGES[selected.reason])
            else:
                raise EmailOwnershipError("unauthorized_email_scope")
        except EmailOwnershipError as exc:
            response = save_response(
                Request(question=question, run_id=req.run_id), role, uid, selected,
                "clarify", MULTIPLE_HELP if str(exc) == "multiple_orders" else REFERENCE_HELP,
                calls=calls,
            )
            response.update(status="clarify", route="identity_verification",
                            email_identity_check=IDENTITY_NOTICE)
            return response


        if selected.path == "workflow":
            tx_kind = classify_transaction_kind(question)
            if email_read_intents:
                tasks = [
                    {
                        "id": index,
                        "tool": intent.tool,
                        "arguments": intent.arguments,
                        "dependencies": list(intent.dependencies),
                        **({"foreach": intent.foreach} if intent.foreach else {}),
                    }
                    for index, intent in enumerate(email_read_intents, start=1)
                ]
                compound_plan = Plan.model_validate(
                    {"decision": "execute", "tasks": tasks}, strict=True
                )
                try:
                    validate(
                        compound_plan,
                        question,
                        allow_read_only_transaction_compound=True,
                    )
                except Invalid:
                    email_read_intents = ()
                else:
                    email_bq = (
                        compile_email_business_query(question, compound_plan.tasks, verified_customer)
                        if verified_customer
                        else None
                    )
                    response = submit(
                        Request(question=question, run_id=req.run_id),
                        role,
                        False,
                        prebuilt_plan=compound_plan,
                        business_query=email_bq,
                        route_path="direct",
                        allow_read_only_transaction_compound=True,
                    )
                    response["transaction_status"] = "approval_required"
                    response["transaction_kind"] = tx_kind
                    response["answer"] = (
                        response.get("answer", "")
                        + "\n\nSeparately, the requested business change still requires explicit operator approval; no transaction was executed."
                    ).strip()
                    return response

            response = save_response(
                Request(question=question, run_id=req.run_id), role, uid, selected,
                "hamilton",
                "This email includes a requested business change. It requires the applicable explicit operator approval workflow; no transaction was executed.",
            )
            response["status"] = "approval_required"
            response["transaction_kind"] = tx_kind
            return response

        # Pin this verified plan through the shared BusinessQuery IR, DAG validator and scheduler.
        plan = Plan.model_validate({
            "decision": "execute",
            "tasks": [
                {"id": n, "tool": intent.tool, "arguments": intent.arguments, "dependencies": []}
                for n, intent in enumerate(email_read_intents, 1)
            ],
        }, strict=True)
        try:
            validate(plan, question)
        except Invalid:
            return save_response(request, role, uid, selected, "clarify", REFERENCE_HELP, calls=calls)
        email_bq = (
            compile_email_business_query(question, plan.tasks, verified_customer)
            if verified_customer
            else None
        )
        response = submit(
            request, role, False, prebuilt_plan=plan, business_query=email_bq, route_path="direct"
        )
        response["email_identity_check"] = (
            "sender address matched customer master and referenced order ownership; mailbox ownership is not authenticated"
        )
        return response


    @api.post("/workflows/po/preview")
    def po_preview(req: PORequest, role: Role = Depends(reader)):  # noqa: B008
        started = perf_counter()
        uid = str(req.run_id or uuid4())
        calls = []
        reader_role = Role(actor=role.actor, permissions={"read"})

        def lookup(name, payload):
            call_started = perf_counter()
            result = invoke_read(name, payload, reader_role)
            calls.append(
                {
                    "tool": name,
                    "arguments": payload.model_dump(mode="json")
                    if hasattr(payload, "model_dump")
                    else payload,
                    "data": result.model_dump(mode="json"),
                    "execution_id": result.execution_id,
                    "backend_operation": {"repository_function": name},
                    "elapsed_ms": (perf_counter() - call_started) * 1000,
                }
            )
            return result

        journal = new_journal(uid, role.actor)
        journal.begin(
            input=req.source,
            path="hamilton",
            route={"path": "hamilton", "reason": "customer PO fixed workflow"},
            intent={"operation": "purchase_order_processing", "entity": "orders"},
            candidate_tools=[
                "get_customer",
                "get_customer_orders",
                "get_part",
                "check_inventory",
            ],
            trace={"stages": []},
        )
        try:
            if req.sender:
                source_order = parsed_po(req.source)
                sender_verified(source_order, req.sender, lookup)
            result = po_workflow(req.source, lookup)
        except ValueError as exc:
            reason = str(exc)
            partial = parsed_po(req.source)
            response = {
                "status": "human_review",
                "reason": reason,
                "answer": f"Human review required: {reason}",
                "parsed_lines": [
                    {"part_code": line.part_code, "quantity": str(line.quantity), "unit": line.unit}
                    for line in partial.lines
                ],
                "source_evidence": [e.__dict__ for e in partial.evidence],
                "missing_fields": list(partial.missing_fields),
                "validation": {
                    "extracted_offsets_valid": source_verified(partial, req.source),
                    "all_required_fields_present": not partial.missing_fields,
                    "master_data_checked": False,
                },
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
            }
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                final_answer=response["answer"],
                trace={
                    "stages": [
                        {"id": "request", "label": "Email / PO input", "status": "succeeded"},
                        {"id": "route", "label": "Hamilton workflow selected", "status": "succeeded"},
                        {"id": "po_validation", "label": "Source and master validation", "status": "failed"},
                        {"id": "approval", "label": "Operator approval", "status": "blocked"},
                    ],
                    "tool_calls": calls,
                    "errors": {"workflow": reason},
                },
            )
            return response

        if result["human_review"]:
            result["status"] = "human_review"
            result["reason"] = "insufficient_inventory"
            answer_text = "Human review required: requested quantity exceeds verified available inventory."
        else:
            result["status"] = "approval_required"
            answer_text = "PO validated against source and master data; explicit operator approval is required."
        journal.update(
            "human_review" if result["human_review"] else "approval_required",
            metrics={"total_ms": (perf_counter() - started) * 1000},
            final_answer=answer_text,
            trace={
                "stages": [
                    {"id": "request", "label": "Email / PO input", "status": "succeeded"},
                    {"id": "route", "label": "Hamilton workflow selected", "status": "succeeded"},
                    {"id": "parse", "label": "Parse source PO", "status": "succeeded"},
                    {"id": "evidence", "label": "Verify original source evidence", "status": "succeeded"},
                    {"id": "master", "label": "Validate exact customer, PO and SKU", "status": "succeeded"},
                    {"id": "inventory", "label": "Check available inventory", "status": "succeeded"},
                    {
                        "id": "approval",
                        "label": "Operator approval",
                        "status": "blocked" if result["human_review"] else "pending",
                    },
                ],
                "tool_calls": calls,
                "source_evidence": result.get("source_evidence"),
                "proposal": result.get("payload"),
                "validation": {"master_valid": True, "human_review": result["human_review"]},
                "workflow_dag": {
                    "nodes": [
                        {"id": "parsed_po", "label": "Extract order data", "status": "succeeded"},
                        {"id": "source_verified", "label": "Verify source evidence", "status": "succeeded"},
                        {"id": "master", "label": "Verify exact customer, PO and parts", "status": "succeeded"},
                        {"id": "inventory", "label": "Check available inventory", "status": "succeeded"},
                        {"id": "proposal", "label": "Build transaction proposal", "status": "succeeded"},
                        {"id": "approval", "label": "Operator approval", "status": "blocked" if result["human_review"] else "pending"},
                    ],
                    "edges": [
                        ["parsed_po", "source_verified"],
                        ["parsed_po", "master"],
                        ["master", "inventory"],
                        ["parsed_po", "proposal"],
                        ["master", "proposal"],
                        ["inventory", "proposal"],
                        ["proposal", "approval"],
                    ],
                },
                "errors": {"workflow": result["reason"]} if result["human_review"] else None,
            },
        )
        result.update(
            answer=answer_text,
            execution_id=uid,
            request_id=uid,
            path="hamilton",
        )
        if result["human_review"]:
            return result
        key = approval_signing_key()
        return {
            "status": "approval_required",
            **result,
            "workflow": "create_order",
            "approval_token": issue(
                result["payload"],
                req.source,
                key,
                identity=req.sender or "",
                workflow="create_order",
                operator=role.actor,
            ),
        }

    @api.post("/workflows/po/approve")
    def po_approve(req: POApproval, role: Role = Depends(principal)):  # noqa: B008
        started = perf_counter()
        if "orders:write" not in role.permissions:
            raise HTTPException(403, "Operator approval required")
        if read_bind is not None:
            raise RuntimeError("Operator writes disabled in read-only context")
        uid = str(req.run_id or uuid4())
        calls = []
        reader_role = Role(actor=role.actor, permissions={"read"})

        def lookup(name, payload):
            call_started = perf_counter()
            result = registry.invoke(name, payload, reader_role)
            calls.append(
                {
                    "tool": name,
                    "arguments": payload.model_dump(mode="json")
                    if hasattr(payload, "model_dump")
                    else payload,
                    "data": result.model_dump(mode="json"),
                    "execution_id": result.execution_id,
                    "elapsed_ms": (perf_counter() - call_started) * 1000,
                }
            )
            return result

        journal = Journal(uid, role.actor)
        if not journal.read():
            journal.begin(
                input=req.source,
                path="hamilton",
                route={"path": "hamilton", "reason": "customer PO approval"},
                intent={"operation": "purchase_order_approval", "entity": "orders"},
                candidate_tools=["get_customer", "get_customer_orders", "get_part", "check_inventory", "create_order"],
                trace={"stages": []},
            )
        previous_trace = (journal.read() or {}).get("trace", {})

        def reject_signature():
            journal.update(
                "failed",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code="approval_invalid",
                final_answer="Approval expired or the validated payload changed.",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                        {"id": "approval_signature", "label": "Verify exact source, sender and transaction payload", "status": "failed"},
                    ],
                    "errors": {"code": "approval_invalid"},
                },
            )
            raise HTTPException(409, "Approval expired or payload changed")

        def replay_response(replay):
            if replay is None:
                return None
            if replay.error:
                raise HTTPException(409, replay.error.code)
            serialized = replay.model_dump(mode="json")
            response = {
                "status": "succeeded",
                "result": serialized,
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
                "answer": "Order transaction was already committed; this approval was safely replayed.",
            }
            journal.update(
                "succeeded",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                final_answer=response["answer"],
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "operator_request", "label": "Repeated approval request", "status": "succeeded"},
                        {"id": "approval_signature", "label": "Verify exact signed payload and source", "status": "succeeded"},
                        {"id": "idempotency", "label": "Return prior committed order", "status": "succeeded"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", [])
                    + [
                        {
                            "tool": "create_order",
                            "arguments": {"payload_sha256": signed_digest},
                            "data": serialized,
                            "execution_id": replay.execution_id,
                            "replayed": True,
                        }
                    ],
                },
            )
            return response


        # Authentication must precede replay lookup and every mutable-state
        # business check. Incomplete requests cannot produce an approval.
        try:
            signed_parsed = parsed_po(req.source)
            if (
                signed_parsed.missing_fields
                or any(line.unit != "unit" for line in signed_parsed.lines)
            ):
                reject_signature()
            signed_proposal = proposal(signed_parsed, {}, [])
            signed_payload = signed_proposal["payload"]
            signed_digest = signed_proposal["payload_sha256"]
            signed_write_payload = signed_payload | {
                "idempotency_key": "po-" + signed_digest[:48]
            }
            signing_key = approval_signing_key()
            if not verify(
                req.approval_token,
                signed_payload,
                req.source,
                signing_key,
                identity=req.sender or "",
                workflow="create_order",
                operator=role.actor,
            ):
                reject_signature()
        except ValueError:
            reject_signature()

        # A successful first approval changes stock and makes its PO a
        # duplicate. Only a valid exact signature may retrieve that replay.
        response = replay_response(
            registry.lookup_replay("create_order", signed_write_payload, role)
        )
        if response:
            return response

        try:
            if req.sender:
                sender_verified(signed_parsed, req.sender, lookup)
            result = po_workflow(req.source, lookup)
            if result["payload"] != signed_payload:
                reject_signature()
            # A concurrent approval may commit after the early lookup but
            # before this workflow's duplicate/inventory checks complete.
            response = replay_response(
                registry.lookup_replay("create_order", signed_write_payload, role)
            )
            if response:
                return response

        except ValueError as exc:
            response = replay_response(
                registry.lookup_replay("create_order", signed_write_payload, role)
            )
            if response:
                return response

            reason = str(exc)
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code=reason,
                final_answer="Human review required: " + reason,
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", []) + [
                        {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                        {"id": "approval_revalidation", "label": "Revalidate source and master data", "status": "failed"},
                        {"id": "approval_signature", "label": "Verify signed approval", "status": "blocked"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", []) + calls,
                    "errors": {"workflow": reason},
                },
            )
            return {
                "status": "human_review",
                "reason": reason,
                "answer": "Human review required: " + reason,
                "request_id": uid,
                "execution_id": uid,
                "path": "hamilton",
            }
        if result["human_review"]:
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code="insufficient_inventory",
                final_answer="Human review required: insufficient inventory.",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", []) + [
                        {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                        {"id": "approval_revalidation", "label": "Revalidate inventory", "status": "failed"},
                        {"id": "approval_signature", "label": "Verify signed approval", "status": "blocked"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", []) + calls,
                    "errors": {"code": "insufficient_inventory"},
                },
            )
            return {
                "status": "human_review",
                "reason": "insufficient_inventory",
                "request_id": uid,
                "execution_id": uid,
                "path": "hamilton",
            }
        payload = signed_write_payload
        from industrial.schemas import CreateOrder

        call_started = perf_counter()
        result = registry.invoke(
            "create_order", CreateOrder.model_validate(payload), role
        )
        serialized = result.model_dump(mode="json")
        calls.append(
            {
                "tool": "create_order",
                "arguments": payload,
                "data": serialized,
                "execution_id": result.execution_id,
                "backend_operation": {"repository_function": "create_order"},
                "elapsed_ms": (perf_counter() - call_started) * 1000,
            }
        )
        verified_state = None
        commit_succeeded = not result.error and result.data is not None
        commit_ok = commit_succeeded
        if commit_succeeded:
            order_check = lookup("get_order_status", {"order_id": result.data.id})
            lines_check = lookup("get_order_lines", {"order_id": result.data.id})
            if order_check.error or order_check.data is None or lines_check.error or lines_check.data is None:
                commit_ok = False
            else:
                expected_map = {
                    line["part_code"]: Decimal(str(line["quantity"]))
                    for line in payload["lines"]
                }
                actual_map = {
                    line.part_code: line.quantity for line in lines_check.data
                }
                commit_ok = (
                    order_check.data.customer_code == payload["customer_code"]
                    and order_check.data.customer_po == payload["customer_po"]
                    and order_check.data.status == result.data.status
                    and order_check.data.version == result.data.version
                    and actual_map == expected_map
                )
                verified_state = {
                    "order": order_check.data.model_dump(mode="json"),
                    "lines": [line.model_dump(mode="json") for line in lines_check.data],
                }
        status = (
            "succeeded"
            if commit_ok
            else ("committed_unverified" if commit_succeeded else "failed")
        )
        answer_text = (
            f"Order {result.data.id} created and verified (status {result.data.status}, version {result.data.version})."
            if commit_ok
            else (
                f"Order {result.data.id} was committed, but post-commit verification failed; do not retry blindly—inspect the order first."
                if commit_succeeded
                else "Order transaction failed; no order was committed. Inspect the recorded validation error."
            )
        )
        response = {
            "workflow": "create_order",
            "status": status,
            "result": serialized,
            "verified_state": verified_state,
            "execution_id": uid,
            "request_id": uid,
            "path": "hamilton",
            "answer": answer_text,
        }
        old_workflow = previous_trace.get("workflow_dag", {})
        approval_edges = (
            [
                ["proposal", "revalidate_approval"],
                ["revalidate_approval", "signed_approval"],
                ["signed_approval", "commit"],
            ]
            if any(node.get("id") == "proposal" for node in old_workflow.get("nodes", []))
            else []
        )
        journal.update(
            status,
            metrics={"total_ms": (perf_counter() - started) * 1000},
            error_code=(
                result.error.code
                if result.error
                else (None if commit_ok else "post_commit_verification_failed")
            ),
            final_answer=response["answer"],
            trace={
                **previous_trace,
                "stages": previous_trace.get("stages", []) + [
                    {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                    {"id": "operator_route", "label": "Hamilton workflow selected", "status": "succeeded"},
                    {"id": "revalidation", "label": "Revalidate source and current master data", "status": "succeeded" if commit_succeeded else "failed"},
                    {"id": "approval_signature", "label": "Verify approval bound to payload", "status": "succeeded"},
                    {"id": "transaction", "label": "Create order transaction", "status": "succeeded" if commit_succeeded else "failed"},
                    {"id": "verify_commit", "label": "Verify committed database state", "status": status},
                ],
                "tool_calls": previous_trace.get("tool_calls", []) + calls,
                "errors": serialized["error"],
                "workflow_dag": {
                    "nodes": old_workflow.get("nodes", [])
                    + [
                        {"id": "revalidate_approval", "label": "Revalidate current state", "status": "succeeded" if commit_succeeded else "failed"},
                        {"id": "signed_approval", "label": "Verify signed approval", "status": "succeeded"},
                        {"id": "commit", "label": "Commit order transaction", "status": "succeeded" if commit_succeeded else "failed"},
                        {"id": "verify_commit", "label": "Verify committed state", "status": status},
                    ],
                    "edges": old_workflow.get("edges", []) + approval_edges,
                },
            },
        )
        return response

    def _run_lifecycle_preview(workflow_name: str, req: PORequest, role: Role):
        started = perf_counter()
        uid = str(req.run_id or uuid4())
        calls = []
        reader_role = Role(actor=role.actor, permissions={"read"})

        def lookup(name, payload):
            call_started = perf_counter()
            result = invoke_read(name, payload, reader_role)
            calls.append(
                {
                    "tool": name,
                    "arguments": payload.model_dump(mode="json")
                    if hasattr(payload, "model_dump")
                    else payload,
                    "data": result.model_dump(mode="json"),
                    "execution_id": result.execution_id,
                    "backend_operation": {"repository_function": name},
                    "elapsed_ms": (perf_counter() - call_started) * 1000,
                }
            )
            return result

        journal = new_journal(uid, role.actor)
        journal.begin(
            input=req.source,
            path="hamilton",
            route={"path": "hamilton", "reason": f"fixed {workflow_name} workflow"},
            intent={"operation": workflow_name, "entity": "orders"},
            candidate_tools=[
                "search_customers",
                "get_customer",
                "get_customer_orders",
                "get_order_status",
                "get_order_lines",
                "list_business_records",
                "check_order_inventory_sufficiency",
                *(["get_part", "check_inventory"] if workflow_name == "amend_order" else []),
            ],
            trace={"stages": []},
        )
        runner = amend_workflow if workflow_name == "amend_order" else cancel_workflow
        parser = amend_parsed if workflow_name == "amend_order" else cancel_parsed
        try:
            result = runner(req.source, lookup, sender=req.sender)
        except ValueError as exc:
            reason = str(exc)
            partial = parser(req.source)
            response = {
                "workflow": workflow_name,
                "status": "human_review",
                "reason": reason,
                "reasons": [reason],
                "eligible": False,
                "answer": f"Human review required: {reason}",
                "source_evidence": [e.__dict__ for e in partial.evidence],
                "missing_fields": list(partial.missing_fields),
                "validation": {
                    "all_required_fields_present": not partial.missing_fields,
                    "customer_ownership_verified": reason not in {
                        "sender_customer_mismatch",
                        "customer_identity_mismatch",
                        "order_ownership_mismatch",
                    },
                    "order_eligible": False,
                },
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
            }
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code=reason,
                final_answer=response["answer"],
                trace={
                    "stages": [
                        {"id": "request", "label": "Order request input", "status": "succeeded"},
                        {"id": "route", "label": "Hamilton workflow selected", "status": "succeeded"},
                        {"id": "validation", "label": "Ownership and order validation", "status": "failed"},
                        {"id": "approval", "label": "Operator approval", "status": "blocked"},
                    ],
                    "tool_calls": calls,
                    "errors": {"workflow": reason},
                },
            )
            return response

        label_noun = "amendment" if workflow_name == "amend_order" else "cancellation"
        if result["human_review"]:
            reason = result["reasons"][0] if result["reasons"] else "validation_failed"
            result["status"] = "human_review"
            result["reason"] = reason
            answer_text = f"Human review required: {label_noun} blocked ({', '.join(result['reasons'])})."
        else:
            result["status"] = "approval_required"
            answer_text = (
                f"Order {result['payload']['order_id']} {label_noun} validated against current records; "
                "explicit operator approval is required before any changes are made."
            )

        journal.update(
            "human_review" if result["human_review"] else "approval_required",
            metrics={"total_ms": (perf_counter() - started) * 1000},
            final_answer=answer_text,
            trace={
                "stages": [
                    {"id": "request", "label": "Order request input", "status": "succeeded"},
                    {"id": "route", "label": "Hamilton workflow selected", "status": "succeeded"},
                    {"id": "parse", "label": f"Parse {label_noun} request", "status": "succeeded"},
                    {"id": "evidence", "label": "Verify source evidence", "status": "succeeded"},
                    {"id": "target", "label": "Verify ownership, order and shipments", "status": "succeeded"},
                    {
                        "id": "validation",
                        "label": f"Validate {label_noun} rules",
                        "status": "succeeded" if not result["human_review"] else "failed",
                    },
                    {
                        "id": "approval",
                        "label": "Operator approval",
                        "status": "blocked" if result["human_review"] else "pending",
                    },
                ],
                "tool_calls": calls,
                "source_evidence": result.get("source_evidence"),
                "proposal": result.get("payload"),
                "validation": result.get("validation"),
                "workflow_dag": result.get("workflow_dag"),
                "errors": {"workflow": result["reasons"]} if result["human_review"] else None,
            },
        )
        result.update(
            answer=answer_text,
            execution_id=uid,
            request_id=uid,
            path="hamilton",
        )
        if result["human_review"]:
            return result
        key = approval_signing_key()
        return {
            "status": "approval_required",
            **result,
            "approval_token": issue(
                result["payload"],
                req.source,
                key,
                identity=req.sender or "",
                workflow=workflow_name,
                operator=role.actor,
            ),
        }

    def _run_lifecycle_approve(workflow_name: str, req: WorkflowApproval, role: Role):
        import hashlib
        import json

        from industrial.schemas import AmendOrder, Change

        started = perf_counter()
        if "orders:write" not in role.permissions:
            raise HTTPException(403, "Operator approval required")
        if read_bind is not None:
            raise RuntimeError("Operator writes disabled in read-only context")
        uid = str(req.run_id or uuid4())
        calls = []
        reader_role = Role(actor=role.actor, permissions={"read"})

        def lookup(name, payload):
            call_started = perf_counter()
            result = registry.invoke(name, payload, reader_role)
            calls.append(
                {
                    "tool": name,
                    "arguments": payload.model_dump(mode="json")
                    if hasattr(payload, "model_dump")
                    else payload,
                    "data": result.model_dump(mode="json"),
                    "execution_id": result.execution_id,
                    "elapsed_ms": (perf_counter() - call_started) * 1000,
                }
            )
            return result

        journal = Journal(uid, role.actor)
        if not journal.read():
            journal.begin(
                input=req.source,
                path="hamilton",
                route={"path": "hamilton", "reason": f"{workflow_name} approval"},
                intent={"operation": workflow_name, "entity": "orders"},
                candidate_tools=[workflow_name],
                trace={"stages": []},
            )
        previous_trace = (journal.read() or {}).get("trace", {})

        def reject_signature():
            journal.update(
                "failed",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code="approval_invalid",
                final_answer="Approval expired or the validated payload changed.",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                        {"id": "approval_signature", "label": "Verify signed workflow, operator, sender and payload", "status": "failed"},
                    ],
                    "errors": {"code": "approval_invalid"},
                },
            )
            raise HTTPException(409, "Approval expired or payload changed")

        signed_payload = req.payload
        if not isinstance(signed_payload, dict) or signed_payload.get("workflow") != workflow_name:
            reject_signature()
        signing_key = approval_signing_key()
        if not verify(
            req.approval_token,
            signed_payload,
            req.source,
            signing_key,
            identity=req.sender or "",
            workflow=workflow_name,
            operator=role.actor,
        ):
            reject_signature()

        digest = hashlib.sha256(
            json.dumps(signed_payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        prefix = "amend-" if workflow_name == "amend_order" else "cancel-"
        write_dict = {
            k: v for k, v in signed_payload.items() if k != "workflow"
        } | {"idempotency_key": prefix + digest[:48]}

        try:
            write_model = (
                AmendOrder.model_validate(write_dict)
                if workflow_name == "amend_order"
                else Change.model_validate(write_dict)
            )
        except Exception:  # noqa: BLE001
            reject_signature()

        def replay_response(replay):
            if replay is None:
                return None
            if replay.error:
                raise HTTPException(409, replay.error.code)
            serialized = replay.model_dump(mode="json")
            noun = "amendment" if workflow_name == "amend_order" else "cancellation"
            response = {
                "workflow": workflow_name,
                "status": "succeeded",
                "result": serialized,
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
                "answer": f"Order {noun} was already committed; this approval was safely replayed.",
            }
            journal.update(
                "succeeded",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                final_answer=response["answer"],
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "operator_request", "label": "Repeated approval request", "status": "succeeded"},
                        {"id": "approval_signature", "label": "Verify signed payload", "status": "succeeded"},
                        {"id": "idempotency", "label": "Return prior committed order", "status": "succeeded"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", [])
                    + [
                        {
                            "tool": workflow_name,
                            "arguments": {"payload_sha256": digest},
                            "data": serialized,
                            "execution_id": replay.execution_id,
                            "replayed": True,
                        }
                    ],
                },
            )
            return response

        # Only after valid signature verification may we consult idempotency replay.
        replayed = replay_response(
            registry.lookup_replay(workflow_name, write_model, role)
        )
        if replayed:
            return replayed

        runner = amend_workflow if workflow_name == "amend_order" else cancel_workflow
        try:
            current = runner(req.source, lookup, sender=req.sender)
        except ValueError as exc:
            replayed = replay_response(
                registry.lookup_replay(workflow_name, write_model, role)
            )
            if replayed:
                return replayed
            reason = str(exc)
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code=reason,
                final_answer=f"Human review required: {reason}",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "approval_revalidation", "label": "Revalidate current order state", "status": "failed"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", []) + calls,
                    "errors": {"workflow": reason},
                },
            )
            return {
                "workflow": workflow_name,
                "status": "human_review",
                "reason": reason,
                "answer": f"Human review required: {reason}",
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
            }

        if current["payload"] != signed_payload:
            # A concurrent transaction may have committed this exact approval just now.
            replayed = replay_response(
                registry.lookup_replay(workflow_name, write_model, role)
            )
            if replayed:
                return replayed
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code="stale_approval",
                final_answer="Order state changed since preview; request a fresh validation before approving.",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "approval_revalidation", "label": "Compare current order state to signed preview", "status": "failed"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", []) + calls,
                    "errors": {"code": "stale_approval"},
                },
            )
            return {
                "workflow": workflow_name,
                "status": "human_review",
                "reason": "stale_approval",
                "answer": "Order state changed since preview; request a fresh validation before approving.",
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
            }

        if current["human_review"]:
            reason = current["reasons"][0] if current["reasons"] else "validation_failed"
            journal.update(
                "human_review",
                metrics={"total_ms": (perf_counter() - started) * 1000},
                error_code=reason,
                final_answer=f"Human review required: {reason}",
                trace={
                    **previous_trace,
                    "stages": previous_trace.get("stages", [])
                    + [
                        {"id": "approval_revalidation", "label": "Revalidate business rules", "status": "failed"},
                    ],
                    "tool_calls": previous_trace.get("tool_calls", []) + calls,
                    "errors": {"workflow": current["reasons"]},
                },
            )
            return {
                "workflow": workflow_name,
                "status": "human_review",
                "reason": reason,
                "reasons": current["reasons"],
                "answer": f"Human review required: {reason}",
                "execution_id": uid,
                "request_id": uid,
                "path": "hamilton",
            }

        call_started = perf_counter()
        result = registry.invoke(workflow_name, write_model, role)
        serialized = result.model_dump(mode="json")
        calls.append(
            {
                "tool": workflow_name,
                "arguments": write_dict,
                "data": serialized,
                "execution_id": result.execution_id,
                "backend_operation": {"repository_function": workflow_name},
                "elapsed_ms": (perf_counter() - call_started) * 1000,
            }
        )
        verified_state = None
        commit_succeeded = not result.error and result.data is not None
        commit_ok = commit_succeeded
        if commit_succeeded:
            order_check = lookup("get_order_status", {"order_id": write_model.order_id})
            if order_check.error or order_check.data is None:
                commit_ok = False
            elif workflow_name == "cancel_order":
                ful_check = lookup("check_order_fulfilment", {"order_id": write_model.order_id})
                commit_ok = (
                    order_check.data.status == "cancelled"
                    and not ful_check.error
                    and ful_check.data is not None
                    and ful_check.data.reserved == 0
                )
                verified_state = {
                    "order": order_check.data.model_dump(mode="json"),
                    "fulfilment": ful_check.data.model_dump(mode="json") if ful_check.data else None,
                }
            else:
                lines_check = lookup("get_order_lines", {"order_id": write_model.order_id})
                expected_map = {
                    line.part_code: line.quantity for line in write_model.lines
                }
                actual_map = {
                    line.part_code: line.quantity for line in (lines_check.data or [])
                }
                commit_ok = (
                    order_check.data.requested_date == write_model.requested_date
                    and order_check.data.version == result.data.version
                    and not lines_check.error
                    and actual_map == expected_map
                )
                verified_state = {
                    "order": order_check.data.model_dump(mode="json"),
                    "lines": [line.model_dump(mode="json") for line in (lines_check.data or [])],
                }

        status = (
            "succeeded"
            if commit_ok
            else ("committed_unverified" if commit_succeeded else "failed")
        )
        noun = "amendment" if workflow_name == "amend_order" else "cancellation"
        answer = (
            f"Order {write_model.order_id} {noun} committed and verified (version {result.data.version}, status {result.data.status})."
            if commit_ok
            else (
                f"Order {write_model.order_id} {noun} was committed, but post-commit verification failed; do not retry blindly—inspect the order first."
                if commit_succeeded
                else f"Order {noun} failed; no database changes were committed. Inspect the recorded validation error."
            )
        )
        old_workflow = previous_trace.get("workflow_dag", {})
        proposal_node = f"{'amend' if workflow_name == 'amend_order' else 'cancel'}_proposal"
        approval_edges = (
            [
                [proposal_node, "revalidate_approval"],
                ["revalidate_approval", "signed_approval"],
                ["signed_approval", "commit"],
                ["commit", "verify_commit"],
            ]
            if any(node.get("id") == proposal_node for node in old_workflow.get("nodes", []))
            else []
        )
        response = {
            "workflow": workflow_name,
            "status": status,
            "result": serialized,
            "verified_state": verified_state,
            "execution_id": uid,
            "request_id": uid,
            "path": "hamilton",
            "answer": answer,
        }
        journal.update(
            status,
            metrics={"total_ms": (perf_counter() - started) * 1000},
            error_code=result.error.code if result.error else (None if commit_ok else "post_commit_verification_failed"),
            final_answer=answer,
            trace={
                **previous_trace,
                "stages": previous_trace.get("stages", [])
                + [
                    {"id": "operator_request", "label": "Approval request", "status": "succeeded"},
                    {"id": "revalidation", "label": "Revalidate current order state", "status": "succeeded"},
                    {"id": "approval_signature", "label": "Verify signed approval", "status": "succeeded"},
                    {"id": "transaction", "label": f"Execute {workflow_name}", "status": "succeeded" if commit_succeeded else "failed"},
                    {"id": "verify_commit", "label": "Verify committed database state", "status": status},
                ],
                "tool_calls": previous_trace.get("tool_calls", []) + calls,
                "errors": serialized["error"],
                "workflow_dag": {
                    "nodes": old_workflow.get("nodes", [])
                    + [
                        {"id": "revalidate_approval", "label": "Revalidate current state", "status": "succeeded"},
                        {"id": "signed_approval", "label": "Verify signed approval", "status": "succeeded"},
                        {"id": "commit", "label": f"Commit {workflow_name}", "status": "succeeded" if commit_succeeded else "failed"},
                        {"id": "verify_commit", "label": "Verify committed state", "status": status},
                    ],
                    "edges": old_workflow.get("edges", []) + approval_edges,
                },
            },
        )
        return response

    @api.post("/workflows/amend/preview")
    def amend_preview(req: PORequest, role: Role = Depends(reader)):  # noqa: B008
        return _run_lifecycle_preview("amend_order", req, role)

    @api.post("/workflows/amend/approve")
    def amend_approve(req: WorkflowApproval, role: Role = Depends(principal)):  # noqa: B008
        return _run_lifecycle_approve("amend_order", req, role)

    @api.post("/workflows/cancel/preview")
    def cancel_preview(req: PORequest, role: Role = Depends(reader)):  # noqa: B008
        return _run_lifecycle_preview("cancel_order", req, role)

    @api.post("/workflows/cancel/approve")
    def cancel_approve(req: WorkflowApproval, role: Role = Depends(principal)):  # noqa: B008
        return _run_lifecycle_approve("cancel_order", req, role)

    @api.post("/query")
    def query(req: Request, role: Role = Depends(reader)):  # noqa: B008
        return submit(req, role, False)

    @api.post("/plan")
    def preview(req: Request, role: Role = Depends(reader)):  # noqa: B008
        return submit(req, role, True)

    @api.get("/runs/{run_id}")
    def status(run_id: UUID, role: Role = Depends(reader)):  # noqa: B008
        try:
            record = Journal(str(run_id), role.actor).read()
        except SQLAlchemyError:
            raise HTTPException(503, "Planner audit unavailable") from None
        if not record:
            raise HTTPException(404, "Run unavailable")
        return record

    @api.get("/runs")
    def history(limit: int = 100, role: Role = Depends(reader)):  # noqa: B008
        if not 1 <= limit <= 200:
            raise HTTPException(422, "Limit must be between 1 and 200")
        try:
            records = Journal.history(role.actor, limit)
        except SQLAlchemyError:
            raise HTTPException(503, "Execution history unavailable") from None
        return records

    @api.post("/records/page")
    def record_page(req: PageRequest, role: Role = Depends(reader)):  # noqa: B008
        journal = Journal(str(req.request_id), role.actor)
        record = journal.read()
        if not record or record.get("path") != "direct":
            raise HTTPException(404, "List execution unavailable")
        trace = record.get("trace") or {}
        original = trace.get("pagination_query")
        if not original:
            raise HTTPException(409, "This execution has no paginated result")
        current = req.query.model_dump()
        if any(
            current.get(key) != value
            for key, value in original.items()
            if key not in {"limit", "offset"}
        ):
            raise HTTPException(403, "Page filters must match the original execution")
        page_started = perf_counter()
        result = registry.invoke("list_business_records", req.query, role)
        call = {
            "tool": "list_business_records",
            "arguments": req.query.model_dump(),
            "data": result.model_dump(mode="json"),
            "execution_id": result.execution_id,
            "backend_operation": {
                "repository_function": "list_business_records",
                "sql_text_persisted": False,
            },
            "elapsed_ms": (perf_counter() - page_started) * 1000,
        }
        calls = trace.setdefault("pagination_calls", [])
        calls.append(call)
        journal.trace(trace=trace)
        if result.error:
            raise HTTPException(409, result.error.code)
        return result.model_dump(mode="json")

    @api.post("/runs/{run_id}/cancel")
    def cancel(run_id: UUID, role: Role = Depends(reader)):  # noqa: B008
        with lock:
            current = active.get(str(run_id))
            if not current or current[0] != role.actor:
                raise HTTPException(404, "No active run")
            current[1].set()
        return {"status": "cancellation_requested"}

    @api.get("/health")
    def health(role: Role = Depends(reader)):  # noqa: B008
        try:
            ready()
            with httpx.Client(base_url=planner_url(), trust_env=False) as client:
                return {"status": "ready", "context": props(client)}
        except (Invalid, SQLAlchemyError, httpx.HTTPError, RuntimeError, ValueError, KeyError):
            raise HTTPException(503, "Check migration and local model server") from None

    return api
