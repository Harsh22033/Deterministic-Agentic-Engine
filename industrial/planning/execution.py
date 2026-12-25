"""LLMCompiler-style task fetching after a complete validation barrier."""

import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event
from uuid import uuid4

from industrial import registry
from industrial.routing import classify
from industrial.schemas import Role

from .audit import Journal
from .local import candidate_tools, propose
from .plan import MAX_FANOUT, Invalid, Plan, resolve, validate

WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="industrial-read")
PLANNER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-plan")
INSUFFICIENT = "Insufficient verified information to answer this request."
MESSAGES = {
    "clarify": "Please specify the exact identifier and any required quantity.",
    "forbidden": "This agent only supports read-only lookups.",
    "unsupported": INSUFFICIENT,
}


def ms(start):
    return round(1000 * (time.monotonic() - start), 3)


def plan_before(question, metrics, stop, planner):
    timeout = float(os.getenv("IAE_PLANNING_TIMEOUT", "90"))
    if not 1 <= timeout <= 600:
        raise Invalid("invalid_planning_timeout")
    deadline = time.monotonic() + timeout
    future = PLANNER.submit(planner, question, metrics, stop)
    while not future.done():
        if stop.is_set() or time.monotonic() >= deadline:
            future.cancel()
            raise Invalid("cancelled" if stop.is_set() else "planning_timeout")
        wait([future], timeout=0.05)
    return validate(
        Plan.model_validate(future.result().model_dump(by_alias=True), strict=True),
        question,
    )


def dispatch(task, args, role, stop, deadline, bind):
    if stop.is_set() or time.monotonic() >= deadline:
        raise Invalid("cancelled")
    return registry.invoke(task.tool, args, role, bind=bind)


def schedule(plan, question, role, journal, stop, bind=None, seconds=20):
    validate(plan, question)
    reader = Role(actor=role.actor, permissions={"read"})
    if "read" not in role.permissions:
        raise Invalid("forbidden_role")
    journal.prepare(plan)
    deadline = time.monotonic() + seconds
    pending = {t.id: t for t in plan.tasks}
    running = {}
    results = {}
    failures = {}

    def evidence_record(task, data, args, execution_ids, *, partial=False):
        record = {
            "tool": task.tool,
            "arguments": args,
            "data": data,
            "execution_ids": execution_ids,
            "backend_operation": {
                "repository_function": task.tool,
                "sql_text_persisted": False,
            },
        }
        if partial:
            record["partial"] = True
        return record

    def prepare_task(task):
        if task.foreach is None:
            return [resolve(task, results)], None
        source_id = task.foreach.collection.task_id()
        collection = results[source_id]["data"]
        if not isinstance(collection, list):
            raise Invalid("invalid_collection_result")
        if len(collection) > min(task.foreach.max_items, MAX_FANOUT):
            raise Invalid("excessive_fanout")
        if any(not isinstance(item, dict) for item in collection):
            raise Invalid("invalid_collection_result")
        resolved = [resolve(task, results, item=item) for item in collection]
        descriptor = {
            "collection_task": source_id,
            "max_items": task.foreach.max_items,
            "item_count": len(resolved),
            "template": task.model_dump(mode="json", by_alias=True)["arguments"],
        }
        return resolved, descriptor

    def finish_task(task_id, state):
        task = state["task"]
        entries = [state["items"][index] for index in range(state["total"])]
        failed_items = [entry for entry in entries if entry["status"] != "succeeded"]
        successful = [entry for entry in entries if entry["status"] == "succeeded"]
        if state["mapped"]:
            data = [entry["data"] for entry in successful]
            args = state["descriptor"]
            execution_ids = [entry["execution_id"] for entry in successful]
            journal_result = {"items": entries, "partial": bool(failed_items)}
        else:
            data = successful[0]["data"] if successful else None
            args = state["args"][0]
            execution_ids = [entry["execution_id"] for entry in successful]
            journal_result = entries[0].get("result") if entries else None
        if failed_items:
            failures[task_id] = "partial_failure" if successful else "task_failed"
        elif not state["mapped"] and data is None:
            failures[task_id] = "no_data"
        record = evidence_record(
            task,
            data,
            args,
            execution_ids,
            partial=bool(failed_items),
        )
        results[task_id] = record
        status = "failed" if task_id in failures else "succeeded"
        journal.task(
            task_id,
            status,
            execution_id=execution_ids[0] if len(execution_ids) == 1 else None,
            error_code=failures.get(task_id),
            elapsed_ms=round((time.monotonic() - state["started"]) * 1000, 3),
            result=journal_result,
        )

    try:
        while pending or running:
            reason = (
                "cancelled"
                if stop.is_set()
                else "timed_out"
                if time.monotonic() >= deadline
                else None
            )
            if reason:
                for tid in pending:
                    journal.task(tid, reason, error_code=reason)
                    failures[tid] = reason
                # Future.cancel() cannot stop an already running tool. Leave its
                # persisted state as running and exclude its eventual output.
                for tid in running:
                    failures[tid] = reason
                break
            for tid, state in list(running.items()):
                for future, (index, args, started) in list(state["active"].items()):
                    if not future.done():
                        continue
                    del state["active"][future]
                    try:
                        result = future.result()
                        serialized = result.model_dump(mode="json")
                        if result.error:
                            entry = {
                                "index": index,
                                "arguments": args,
                                "status": "failed",
                                "error_code": result.error.code,
                                "execution_id": result.execution_id,
                                "result": serialized,
                            }
                        else:
                            data = serialized.get("data")
                            if data is None:
                                entry = {
                                    "index": index,
                                    "arguments": args,
                                    "status": "failed",
                                    "error_code": "no_data",
                                    "execution_id": result.execution_id,
                                    "result": serialized,
                                }
                            else:
                                entry = {
                                    "index": index,
                                    "arguments": args,
                                    "status": "succeeded",
                                    "data": data,
                                    "execution_id": result.execution_id,
                                    "elapsed_ms": ms(started),
                                    "result": serialized,
                                }
                    except (RuntimeError, ValueError, TypeError, KeyError):
                        entry = {
                            "index": index,
                            "arguments": args,
                            "status": "failed",
                            "error_code": "task_failed",
                            "execution_id": None,
                        }
                    state["items"][index] = entry
                if (
                    state["next"] == state["total"]
                    and not state["active"]
                ):
                    finish_task(tid, state)
                    del running[tid]
            for tid, task in list(pending.items()):
                if stop.is_set() or time.monotonic() >= deadline:
                    break
                if failures.keys() & set(task.dependencies):
                    failures[tid] = "dependency_failed"
                    journal.task(tid, "blocked", error_code=failures[tid])
                elif set(task.dependencies) <= results.keys() and len(running) < 8:
                    try:
                        args, descriptor = prepare_task(task)
                    except Invalid as exc:
                        failures[tid] = str(exc)
                        journal.task(tid, "failed", error_code=str(exc))
                    else:
                        if not args:
                            results[tid] = evidence_record(
                                task,
                                [],
                                descriptor,
                                [],
                            )
                            journal.task(
                                tid,
                                "succeeded",
                                elapsed_ms=0.0,
                                result={"items": [], "partial": False},
                                arguments=descriptor,
                            )
                        else:
                            arguments = descriptor if descriptor is not None else args[0]
                            journal.task(tid, "running", arguments=arguments)
                            running[tid] = {
                                "task": task,
                                "args": args,
                                "descriptor": descriptor,
                                "mapped": task.foreach is not None,
                                "next": 0,
                                "total": len(args),
                                "active": {},
                                "items": {},
                                "started": time.monotonic(),
                            }
                else:
                    continue
                del pending[tid]
            active_count = sum(len(state["active"]) for state in running.values())
            for state in running.values():
                while state["next"] < state["total"] and active_count < 4:
                    index = state["next"]
                    state["next"] += 1
                    args = state["args"][index]
                    future = WORKERS.submit(
                        dispatch,
                        state["task"],
                        args,
                        reader,
                        stop,
                        deadline,
                        bind,
                    )
                    state["active"][future] = (index, args, time.monotonic())
                    active_count += 1
            if running:
                futures = [
                    future
                    for state in running.values()
                    for future in state["active"]
                ]
                if futures:
                    wait(futures, timeout=0.05, return_when=FIRST_COMPLETED)
    finally:
        # Cancel queued work only. Running DB operations are not reported as
        # terminated and remain marked running until their worker completes.
        for state in running.values():
            for future in state["active"]:
                future.cancel()
    return dict(sorted(results.items())), failures


def answer(evidence):
    """Deterministic evidence rendering with no free-form model claims."""

    def row(item):
        return ", ".join(
            f"{k}={v if v is not None else 'unavailable'}" for k, v in item.items()
        )

    lines = []
    for record in evidence.values():
        name, data = record["tool"], record["data"]
        label = (
            "Candidates for review"
            if name.startswith("search_")
            else name.replace("_", " ")
        )
        lines.append(f"{label} ({row(record['arguments'])})")
        if isinstance(data, dict) and "rows" in data and "columns" in data:
            lines.append(
                f"total={data['total']} offset={data['offset']} page_size={len(data['rows'])}"
            )
            lines.extend(row(item) for item in data["rows"])
            for note in data.get("notes") or ():
                lines.append(f"Note: {note}")
        elif isinstance(data, dict) and "records" in data:
            lines.append(
                f"total={data['total']} offset={data['offset']} page_size={len(data['records'])}"
            )
            lines.extend(row(item) for item in data["records"])
        else:
            for item in data if isinstance(data, list) else [data]:
                lines.append(row(item))
    return "\n".join(lines) or INSUFFICIENT


def run(
    question,
    role,
    *,
    run_id=None,
    stop=None,
    dry=False,
    bind=None,
    planner=propose,
    seconds=20,
    prebuilt_plan=None,
    business_query=None,
    route_path=None,
    planning_context=None,
    planning_feedback=None,
    max_planner_attempts=None,
    allow_read_only_transaction_compound=False,
):
    if "read" not in role.permissions:
        raise Invalid("forbidden_role")
    stop = stop or Event()
    journal = Journal(run_id or str(uuid4()), role.actor, bind)
    classified = classify(question)
    selected_tools = sorted(
        {intent.tool for intent in classified.intents}
        if prebuilt_plan is not None and classified.intents
        else candidate_tools(question)
    )
    selected_path = route_path or "llmcompiler"
    initial_trace = {
        "stages": [
            {"id": "request", "label": "User query", "status": "succeeded"},
            {
                "id": "classifier",
                "label": "Intent classifier",
                "status": "succeeded",
            },
            {"id": "route", "label": "Selected route", "status": "succeeded"},
        ],
        "tool_calls": [],
    }
    journal.begin(
        input=question,
        intent={
            "intent": classified.intent,
            "operation": classified.operation,
            "entity": classified.entity,
            "scope": classified.scope,
            "entities": {
                "parts": list(classified.entities.parts),
                "customers": list(classified.entities.customers),
                "orders": list(classified.entities.orders),
                "po_refs": list(classified.entities.po_refs),
                "production_orders": list(classified.entities.production_orders),
                "suppliers": list(classified.entities.suppliers),
                "shipments": list(classified.entities.shipments),
                "quantities": [str(value) for value in classified.entities.quantities],
                "dates": [value.isoformat() for value in classified.entities.dates],
                "invalid_dates": list(classified.entities.invalid_dates),
            },
            "filters": classified.filters,
            "intents": [
                {
                    "operation": intent.operation,
                    "entity": intent.entity,
                    "scope": intent.scope,
                    "identifiers": intent.identifiers,
                    "filters": intent.filters,
                    "requested_output": list(intent.requested_output),
                    "tool": intent.tool,
                    "arguments": intent.arguments,
                    "dependencies": list(intent.dependencies),
                    "foreach": intent.foreach,
                }
                for intent in classified.intents
            ],
        },
        route={
            "path": selected_path,
            "classifier_path": classified.path,
            "reason": (
                "deterministic_plan_preflight_failed"
                if planning_feedback
                else classified.reason
                if prebuilt_plan is not None
                else classified.reason or "dynamic read plan"
            ),
        },
        candidate_tools=selected_tools,
        path=selected_path,
        trace=initial_trace,
    )
    metrics = {}
    if planning_context is not None:
        metrics["routing_context"] = planning_context
    if planning_feedback:
        metrics["routing_feedback"] = planning_feedback
        metrics["preflight_validation_error"] = planning_feedback.split(":", 1)[0]
    if max_planner_attempts is not None:
        metrics["max_attempts"] = max_planner_attempts
    out = {
        "run_id": journal.id,
        "candidate_tools": selected_tools,
        "metrics": metrics,
        "status": "failed",
        "path": selected_path,
        "answer": INSUFFICIENT,
        "evidence": {},
        "errors": {},
    }
    start = time.monotonic()
    decision = None
    error = None
    try:
        if prebuilt_plan is not None:
            plan = validate(
                prebuilt_plan,
                question,
                allow_read_only_transaction_compound=allow_read_only_transaction_compound,
            )
            metrics["planning_ms"] = 0.0
        else:
            # --- Generalized compiler path (Milestone 3) ---
            # Try BusinessQuery interpretation + compilation before invoking the
            # local Qwen model.  Falls back silently when the query is not fully
            # representable by the deterministic compiler.
            compiled_plan = None
            if planning_context is None and not planning_feedback:
                try:
                    from industrial.business_query import compile_query, interpret_query
                    bq = interpret_query(question)
                    if bq.complete:
                        compiled_dict = compile_query(bq)
                        if compiled_dict:
                            candidate = Plan.model_validate(compiled_dict, strict=True)
                            compiled_plan = validate(
                                candidate,
                                question,
                                allow_read_only_transaction_compound=allow_read_only_transaction_compound,
                            )
                            metrics["compiler_path"] = "business_query"
                except (ValueError, TypeError, KeyError, AttributeError):
                    compiled_plan = None
            if compiled_plan is not None:
                plan = compiled_plan
                metrics["planning_ms"] = ms(start)
                selected_path = route_path or "compiler"
            else:
                try:
                    plan = plan_before(question, metrics, stop, planner)
                finally:
                    metrics["planning_ms"] = ms(start)
        if stop.is_set():
            raise Invalid("cancelled")
        if plan.decision == "execute":
            from industrial.business_query import bind_reads, compile_query
            query = business_query or bind_reads(plan.tasks, question)
            hint = query.operations[0].tool_hint
            metrics["interpretation"] = (
                "planner" if metrics.get("attempts") else
                "bound" if hint and hint.bindings is not None else "native"
            )
            compiled = Plan.model_validate(compile_query(query), strict=True)
            if compiled != plan:
                raise Invalid("semantic_binding_mismatch")
            plan = validate(compiled, question, allow_read_only_transaction_compound=allow_read_only_transaction_compound)
            metrics["business_query"] = query.model_dump(mode="json", by_alias=True)
            metrics["compiler_path"] = "business_query"
        decision = plan.decision
        out["plan"] = plan.model_dump(by_alias=True)
        journal.trace(
            planner_output=out["plan"],
            validated_plan=out["plan"],
            trace={
                **initial_trace,
                "validation": {"valid": True, "task_count": len(plan.tasks)},
                "stages": initial_trace["stages"]
                + [
                    {
                        "id": "planner",
                        "label": "Deterministic planner" if prebuilt_plan is not None else "LLMCompiler planner",
                        "status": "skipped" if metrics.get("policy") or prebuilt_plan is not None else "succeeded",
                        "details": "Classifier-composed deterministic read DAG; SLM not invoked."
                        if prebuilt_plan is not None
                        else "Deterministic policy decision; SLM not invoked."
                        if metrics.get("policy")
                        else None,
                    },
                    {
                        "id": "validation",
                        "label": "DAG validation",
                        "status": "succeeded",
                    },
                ],
            },
        )
        if decision != "execute":
            out.update(answer=MESSAGES[decision], status=decision)
        elif dry:
            out.update(answer=None, status="validated")
        else:
            before = time.monotonic()
            evidence, failures = schedule(
                plan, question, role, journal, stop, bind, seconds
            )
            metrics["execution_ms"] = ms(before)
            out.update(errors=failures, evidence=evidence)
            journal.trace(
                trace={
                    **initial_trace,
                    "stages": initial_trace["stages"]
                    + [
                        {
                            "id": "planner",
                            "label": "Deterministic planner" if prebuilt_plan is not None else "LLMCompiler planner",
                            "status": "succeeded",
                            "elapsed_ms": metrics.get("planning_ms"),
                        },
                        {
                            "id": "validation",
                            "label": "DAG validation",
                            "status": "succeeded",
                        },
                        {
                            "id": "task_fetching",
                            "label": "Task Fetching Unit",
                            "status": "failed" if failures else "succeeded",
                            "elapsed_ms": metrics.get("execution_ms"),
                        },
                        {
                            "id": "aggregation",
                            "label": "Result aggregation",
                            "status": "succeeded" if evidence else "skipped",
                        },
                    ],
                    "tool_calls": list(evidence.values()),
                    "slm_invocation": metrics.get("attempts", []),
                    "errors": failures,
                }
            )
            if failures:
                error = next(iter(failures.values()))
                if "unresolved_name" in failures.values() and set(failures.values()) <= {"unresolved_name","dependency_failed"}:
                    messages = []
                    for item in evidence.values():
                        if item["tool"] != "resolve_master_name" or item["data"]["state"]=="unique":
                            continue
                        candidates = item["data"]["candidates"]
                        name = item["arguments"]["name"]
                        messages.append(f"Please specify the exact code for {name}. Matches: " + ", ".join(candidates)
                                        if candidates else f"No verified match for {name}. Please check the name or provide the exact identifier.")
                    out.update(status="clarify",answer=" ".join(messages))
                for state in ("cancelled", "timed_out"):
                    if state in failures.values():
                        out["status"] = error = state
            else:
                from industrial.response_renderer import render_execution_response

                try:
                    rendered = render_execution_response(
                        question=question,
                        classified=classified,
                        plan=plan,
                        query=query,
                        evidence=evidence,
                        failures=failures,
                    )
                except ValueError as exc:
                    if str(exc) == "missing_requested_output":
                        out.update(status="failed", answer=INSUFFICIENT)
                    raise Invalid(str(exc)) from None
                # Enforce response coverage gate on the delivered response path,
                # not merely as diagnostic metadata.
                issue_codes = {issue.code for issue in rendered.coverage.issues}
                hard_block = issue_codes & {
                    "internal_metadata_leak",
                    "hidden_partial_failure",
                    "misleading_success_status",
                }
                if hard_block:
                    out.update(
                        answer=INSUFFICIENT,
                        status="failed",
                        business_response=rendered.model_dump(mode="json"),
                    )
                    error = "response_coverage_failed"
                elif rendered.outcome == "complete" and not rendered.coverage.complete:
                    out.update(
                        answer=rendered.answer,
                        status="failed",
                        business_response=rendered.model_dump(mode="json"),
                    )
                    error = "incomplete_response_coverage"
                else:
                    out.update(
                        answer=rendered.answer,
                        status=(
                            "clarify"
                            if rendered.outcome == "clarification"
                            else "unsupported"
                            if rendered.outcome == "unsupported"
                            else "succeeded"
                        ),
                        business_response=rendered.model_dump(mode="json"),
                    )
                if rendered.projected:
                    out["projected"] = True
    except Invalid as exc:
        error = str(exc)
        if error in ("cancelled", "planning_timeout"):
            out["status"] = "cancelled" if error == "cancelled" else "timed_out"
    except (RuntimeError, ValueError, TypeError, KeyError):
        error = "execution_error"
    metrics["total_ms"] = ms(start)
    out["error_code"] = error
    out["metrics"] = metrics
    previous_trace = (journal.read() or {}).get("trace", {})
    final_stages = list(previous_trace.get("stages", initial_trace["stages"]))
    if metrics.get("attempts") and not any(
        stage.get("id") == "planner" for stage in final_stages
    ):
        final_stages.append(
            {
                "id": "planner",
                "label": "Deterministic planner" if prebuilt_plan is not None else "LLMCompiler planner",
                "status": "failed" if error else "succeeded",
                "elapsed_ms": metrics.get("planning_ms"),
            }
        )
    final_stages.append(
        {
            "id": "answer",
            "label": "Final grounded answer" if not dry else "Response generation skipped",
            "status": (
                "skipped"
                if dry
                else "succeeded" if out.get("answer") else "failed"
            ),
        }
    )
    journal.update(
        out["status"],
        decision=decision,
        error_code=error,
        metrics=metrics,
        final_answer=out.get("answer"),
        trace={
            **initial_trace,
            **previous_trace,
            "stages": final_stages,
            "final_status": out["status"],
            "error_code": error,
            "slm_invocation": metrics.get("attempts", []),
        },
    )
    return out
