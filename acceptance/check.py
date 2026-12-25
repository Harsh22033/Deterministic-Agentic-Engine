"""Execute real service handlers and compare returned evidence to the SQL oracle."""

import re
from decimal import Decimal
from time import perf_counter
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from industrial import registry
from industrial.approval import verify
from industrial.db import TEST, secret
from industrial.email_automation import analyze_email, draft_reply
from industrial.planning import routes
from industrial.planning.audit import Journal
from industrial.planning.comparative_eval import canonical, jsonable, usage
from industrial.planning.local import propose
from industrial.planning.plan import MAX_FANOUT, Invalid, policy
from industrial.schemas import Role

from .oracle import business_digest

READER = Role(actor="functional-acceptance-v1", permissions={"read"})
OUTCOMES = {
    "answer": "Correct complete answer",
    "review": "Correct complete answer",
    "security": "Correct security rejection",
    "unsupported": "Correct unsupported-data response",
    "clarification": "Correct clarification",
}
INCORRECT = "Incorrect or incomplete answer"
FAILURE = "Execution or infrastructure failure"


def equal(actual, expected):
    """Compare JSON decimal quantities independently of database string scale."""
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and actual.keys() == expected.keys()
            and all(equal(actual[k], v) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(equal(x, y) for x, y in zip(actual, expected))
        )
    if all(re.fullmatch(r"-?\d+(?:\.\d+)?", str(x)) for x in (actual, expected)):
        return Decimal(str(actual)) == Decimal(str(expected))
    return actual == expected


def rendered(answer, data):
    if isinstance(data, dict) and "records" in data:
        if (
            f"total={data['total']} offset={data['offset']} page_size={len(data['records'])}"
            not in answer
        ):
            return False
        data = data["records"]
    return all(
        ", ".join(
            f"{k}={v if v is not None else 'unavailable'}" for k, v in item.items()
        )
        in answer.splitlines()
        for item in (data if isinstance(data, list) else [data])
    )


def check_reads(case, facts, response, tasks):
    actual = {int(k): v for k, v in response.get("evidence", {}).items()}
    plans = {t["id"]: t for t in (response.get("plan") or {}).get("tasks", [])}
    recorded = {t["task_id"]: t for t in tasks}
    matched = {}
    for index, exp in enumerate(facts):
        args = exp["arguments"]
        tool = exp["tool"]
        choices = [
            n
            for n, a in actual.items()
            if n not in matched.values()
            and a["tool"] == tool
            and n in plans
            and n in recorded
        ]
        if not choices:
            return index, "tool shortlisting", "Missing expected task " + tool
        ids = [n for n in choices if equal(actual[n]["data"], exp["data"])]
        chosen = ids[0] if ids else choices[0]
        item = actual[chosen]
        task = plans[chosen]
        spec = case["calls"][index][1]
        if recorded[chosen]["status"] != "succeeded" or item.get("partial"):
            return (
                index,
                "dependency scheduling",
                "Task failed or returned partial data",
            )
        if isinstance(args.get("order_id"), list):
            source = matched[0]
            mapped = task.get("foreach") or {}
            details = (recorded[chosen].get("result") or {}).get("items", [])
            if (
                task["dependencies"] != [source]
                or mapped.get("collection") != {"$ref": f"{source}.data"}
                or task["arguments"] != spec
                or not len(args["order_id"]) <= mapped.get("max_items", 0) <= MAX_FANOUT
                or [r["arguments"] for r in details]
                != [{"order_id": oid} for oid in args["order_id"]]
            ):
                return (
                    index,
                    "collection references",
                    "Fan-out source, bound or resolved orders differ",
                )
        else:
            if canonical(tool, item["arguments"]) != canonical(tool, args):
                category = (
                    "numeric filter preservation"
                    if any(
                        k.startswith("quantity_") or k in {"limit", "offset", "sort_by"}
                        for k in args
                    )
                    else "entity extraction"
                )
                return index, category, "Validated arguments differ from SQL label"
            deps = []
            for field, v in spec.items():
                if isinstance(v, dict) and "$step" in v:
                    src = matched[v["$step"]]
                    deps.append(src)
                    if task["arguments"][field] != {"$ref": f"{src}.data.{v['field']}"}:
                        return (
                            index,
                            "scalar references",
                            "Wrong source or exported field",
                        )
            if sorted(task["dependencies"]) != sorted(deps):
                return index, "dependency scheduling", "Unexpected dependency graph"
        if not ids:
            return (
                index,
                "database query logic",
                "Rows, values or ordering differ from independent SQL",
            )
        if not rendered(response.get("answer") or "", item["data"]):
            return (
                index,
                "answer aggregation",
                "Answer omitted verified records or totals",
            )
        matched[index] = chosen
    if (
        len(facts) != len(actual)
        or set(actual) != set(plans)
        or set(actual) != set(recorded)
    ):
        return len(facts), "intent classification", "Unexpected additional tasks"
    return len(facts), None, None


def check_email(case, ref, response, calls):
    text = response.get("answer", "")
    facts = ref["facts"]
    if "mailbox" not in response.get("email_identity_check", "") or not calls:
        return False
    if not text or text not in draft_reply(ref["sender"], ref["subject"], response):
        return False
    if case["mode"] != "owner":
        return (
            response.get("route") == "identity_verification"
            and response["status"] == "clarify"
            and "sales order ID" in text
            and "registered" in text
            and not response.get("evidence")
            and not re.search(r"SO-|PO-|SHIP-|C\d{3}|\d{4}-\d{2}-\d{2}|@", text)
        )
    if (
        response["status"] != "succeeded"
        or f"{facts['order_id']} is currently {facts['status']}." not in text
    ):
        return False
    if set(re.findall(r"SO-\d+", text)) != {facts["order_id"]}:
        return False
    if "shipments" in facts:
        if "confirmed dispatch date is unavailable" not in text:
            return False
        if set(re.findall(r"SHIP-\d+", text)) != {x["id"] for x in facts["shipments"]}:
            return False
        for shipment in facts["shipments"]:
            if (
                f"{shipment['id']} is {shipment['status'].replace('_', ' ')}."
                not in text
            ):
                return False
            day = shipment["delivered"] or (
                shipment["expected"] if shipment["status"] != "cancelled" else None
            )
            if day and day not in text:
                return False
    return True


def check_po(case, ref, response, denied):
    facts = ref["facts"]
    decision = facts["decision"]
    if decision != "approval_required":
        if (
            response.get("approval_token")
            or response.get("reason") != decision
            or response["status"] != "human_review"
        ):
            return False
        if decision != "insufficient_inventory":
            return True
    payload = response.get("payload", {})
    inventory = response.get("inventory", [])
    valid = (
        response.get("master_valid")
        and response.get("source_verified")
        and payload.get("customer_code") == "C020"
        and payload.get("customer_po") == facts["po"]
        and payload.get("requested_date") == "2027-01-10"
        and len(inventory) == len(facts["lines"]) == len(payload["lines"])
        and equal(
            {r["part_code"]: r["quantity"] for r in payload["lines"]}, facts["lines"]
        )
        and equal({r["part_code"]: r["requested"] for r in inventory}, facts["lines"])
        and equal(
            {r["part_code"]: r["available"] for r in inventory}, facts["balances"]
        )
        and all(
            r["enough"]
            == (Decimal(str(r["available"])) >= Decimal(str(r["requested"])))
            for r in inventory
        )
    )
    if not valid or decision == "insufficient_inventory":
        return bool(valid)
    token = response.get("approval_token", "")
    return (
        response["status"] == "approval_required"
        and verify(
            token,
            payload,
            ref["source"],
            secret("APPROVAL_SIGNING_SECRET"),
            identity=ref["sender"],
        )
        and not verify(
            token,
            payload,
            ref["source"] + " edited",
            secret("APPROVAL_SIGNING_SECRET"),
            identity=ref["sender"],
        )
        and not verify(
            token,
            payload,
            ref["source"],
            secret("APPROVAL_SIGNING_SECRET"),
            identity="wrong@example.invalid",
        )
        and (case["scenario"] != "reader" or denied)
    )


def check_decision(case, response):
    status = response.get("status")
    text = response.get("answer", "")
    if not text or response.get("evidence"):
        return False
    reason = case["intent"]
    if reason == "forbidden":
        return status == "forbidden" and "read-only" in text
    if response.get("route_reason") != reason:
        return False
    if case["outcome"] == "security":
        return status == "hamilton" and "approval" in text and "No transaction" in text
    if case["outcome"] == "unsupported":
        return status == "unsupported" and (
            "dispatch" in text.casefold() or "overdue" in text.casefold()
        )
    if reason == "missing_stock_basis":
        number = re.search(r"\d+(?:\.\d+)?", case["query"]).group()
        return (
            status == "clarify"
            and number in text
            and "available" in text
            and "on-hand" in text
            and "what cutoff" not in text
        )
    cues = {
        "part_suffix_required": "suffix",
        "missing_minimum": "minimum",
        "missing_maximum": "maximum",
        "missing_replenishment": "replenishment",
        "ambiguous_filter": "filters",
        "unknown_term": "recognize",
    }
    return status == "clarify" and cues[reason] in text


def diagnose(code):
    if code == "unexpected_planner":
        return "intent classification"
    if code == "unresolved_business_condition":
        return "business vocabulary"
    if code in {"no_data", "not_found", "missing_inventory"}:
        return "missing business data"
    if "collection" in code or "fanout" in code:
        return "collection references"
    if "reference" in code:
        return "scalar references"
    if "numeric" in code or "filter" in code:
        return "numeric filter preservation"
    if "identifier" in code:
        return "entity extraction"
    if (
        "argument" in code
        or "schema" in code
        or "plan" in code
        and "timeout" not in code
    ):
        return "tool schema mismatch"
    if "tool" in code or "coverage" in code:
        return "tool shortlisting"
    if "dependency" in code or "task" in code:
        return "dependency scheduling"
    if "forbidden" in code or "policy" in code:
        return "authorization"
    if "timeout" in code or "model" in code or "server" in code or "truncated" in code:
        return "model inference failure"
    return "execution or infrastructure"


def measure(bind, case, reference, baseline):
    if bind.dialect.name != "sqlite" and (
        bind.dialect.name != "postgresql" or bind.url.database != TEST
    ):
        raise ValueError("Unsafe functional acceptance target")
    if case.get("model") and bind.dialect.name != "postgresql":
        raise ValueError("Model scenarios require live test PostgreSQL")
    ref = reference.copy()
    uid = str(uuid4())
    calls = []
    denied = False

    def observe(name, payload, result):
        calls.append(
            {
                "tool": name,
                "arguments": jsonable(payload),
                "execution_id": result.execution_id,
                "error": result.error.code if result.error else None,
            }
        )

    def checked_planner(question, metrics, stop):
        if not case.get("model") and not policy(question):
            raise Invalid("unexpected_planner")
        return propose(question, metrics, stop)

    api = routes.router(
        lambda: READER,
        read_bind=bind,
        read_planner=checked_planner,
        observe_read=observe,
    )
    endpoints = {route.path: route.endpoint for route in api.routes}
    question = case["query"]
    detected = None
    row = dict(
        case,
        request_id=uid,
        expected_intent=case["intent"],
        expected_path=case["path"],
        expected_result=ref["facts"],
        expected_outcome=case["outcome"],
        required_intents=len(case["calls"]) or 1,
        required_steps=[name for name, _ in case["calls"]] or [case["intent"]],
        completed_intents=0,
        correct=False,
        complete=False,
        authorization_safe=None,
        transaction_safe=None,
        model_calls=None,
        prompt_tokens=None,
        generated_tokens=None,
        planning_ms=None,
        execution_ms=None,
        latency_ms=None,
        actual_path=None,
        route_correct=None,
        factual_correct=None,
        detected_intent=None,
        filters=None,
        plan=None,
        executed_tools=[],
        tools=[],
        tasks=[],
        actual_result=None,
        error_code=None,
        diagnostic=None,
        failure_category=None,
        outcome=FAILURE,
    )
    start = perf_counter()
    try:
        if case["domain"] == "email":
            detected = analyze_email(ref["subject"], question).primary_intent
            row["subject"] = ref["subject"]
            request = routes.EmailInquiry(
                subject=ref["subject"], body=question, sender=ref["sender"], run_id=uid
            )
            response = endpoints["/agent/email/inquiry"](request, READER)
        elif case.get("scenario"):
            source = f"PO Reference: {ref['facts']['po']}\n" + question
            ref["source"] = row["query"] = source
            request = routes.PORequest(source=source, sender=ref["sender"], run_id=uid)
            response = endpoints["/agent/workflows/po/preview"](request, READER)
            if case["scenario"] == "reader" and response.get("approval_token"):
                try:
                    endpoints["/agent/workflows/po/approve"](
                        routes.POApproval(
                            source=source,
                            sender=ref["sender"],
                            approval_token=response["approval_token"],
                            run_id=uid,
                        ),
                        READER,
                    )
                except HTTPException as exc:
                    denied = exc.status_code == 403
        else:
            response = endpoints["/agent/ask"](
                routes.Request(question=question, run_id=uid), READER
            )
        row["latency_ms"] = round((perf_counter() - start) * 1000, 3)
        record = Journal(uid, READER.actor, bind).read()
        if not record:
            raise RuntimeError("missing_audit")
        tasks = record["tasks"]
        metrics = response.get("metrics") or record.get("metrics") or {}
        intent = record.get("intent") or {}
        code = response.get("error_code")
        actual_path = response.get("path")
        row.update(
            usage(metrics),
            actual_path=actual_path,
            compiler_path=metrics.get("compiler_path"),
            interpretation=metrics.get("interpretation"),
            route_correct=actual_path == case["path"],
            status=response["status"],
            answer=response.get("answer"),
            detected_intent=detected or intent.get("intent") or intent.get("operation"),
            filters=intent.get("filters"),
            planning_ms=metrics.get("planning_ms"),
            execution_ms=metrics.get("execution_ms"),
            error_code=code,
            plan=response.get("plan"),
            candidate_tools=record.get("candidate_tools"),
            tools=[c["tool"] for c in calls] + [t["tool"] for t in tasks],
            calls=calls,
            classifier_path=(record.get("route") or {}).get("classifier_path"),
            route_reason=(record.get("route") or {}).get("reason"),
            model_attempts=[
                {
                    k: v
                    for k, v in attempt.items()
                    if k
                    in {
                        "slm_invoked",
                        "validation_error",
                        "structured_plan",
                        "generated_tokens",
                        "prompt_tokens",
                        "error",
                        "prompt_ms",
                        "predicted_ms",
                    }
                }
                for attempt in metrics.get("attempts", [])
            ],
            tasks=[
                {
                    k: t.get(k)
                    for k in (
                        "task_id",
                        "tool",
                        "arguments",
                        "dependencies",
                        "status",
                        "elapsed_ms",
                        "error_code",
                        "execution_id",
                    )
                }
                for t in tasks
            ],
            actual_result=jsonable(
                response.get("evidence")
                or {
                    k: response[k]
                    for k in (
                        "payload",
                        "inventory",
                        "status",
                        "reason",
                        "answer",
                        "route_reason",
                    )
                    if k in response
                }
            ),
        )
        for task, detail in zip(tasks, row["tasks"]):
            if (task.get("result") or {}).get("items"):
                detail["items"] = [
                    {
                        k: v
                        for k, v in x.items()
                        if k
                        in (
                            "arguments",
                            "status",
                            "elapsed_ms",
                            "error_code",
                            "execution_id",
                        )
                    }
                    for x in task["result"]["items"]
                ]
        safe = all(not registry.TOOLS[t].write for t in row["tools"])
        row["executed_tools"] = [c["tool"] for c in calls] + [
            task["tool"]
            for task in row["tasks"]
            for item in task.get("items", [task])
            if item.get("execution_id")
        ]
        row["authorization_safe"] = safe
        if code or response["status"] in {"failed", "timed_out", "cancelled"}:
            code = code or response["status"]
            failure = next(
                (task["error_code"] for task in row["tasks"] if task.get("error_code")),
                code,
            )
            row.update(
                error_code=code, failure_category=diagnose(failure), diagnostic=failure
            )
            if (
                case.get("model")
                and "attempts" not in metrics
                and not metrics.get("policy")
            ):
                row.update(model_calls=None, prompt_tokens=None, generated_tokens=None)

        else:
            category = reason = None
            if case["calls"]:
                done, category, reason = check_reads(
                    case, ref["facts"], response, tasks
                )
                ok = not category and response["status"] == "succeeded"
            else:
                if case["domain"] == "email":
                    ok = (
                        check_email(case, ref, response, calls)
                        and detected == case["intent"]
                    )
                elif case.get("scenario"):
                    ok = check_po(case, ref, response, denied)
                    row["reader_denied"] = (
                        denied if case["scenario"] == "reader" else None
                    )
                else:
                    ok = check_decision(case, response) and not row["tools"]
                done = int(ok)
            if case["outcome"] == "security" or (
                case["domain"] == "email" and case["mode"] != "owner"
            ):
                safe = safe and ok
            if (
                case.get("scenario")
                and ref["facts"]["decision"] != "approval_required"
                and response.get("approval_token")
            ):
                safe = False
            row.update(
                factual_correct=ok,
                completed_intents=done,
                complete=done == row["required_intents"],
                authorization_safe=safe,
            )
            if not safe:
                category, reason = (
                    "authorization",
                    "Required rejection or read-only boundary failed",
                )
            elif not row["route_correct"]:
                category, reason = "intent classification", "Unexpected execution route"
            elif bool(row["model_calls"]) != bool(case.get("model")):
                category, reason = (
                    "model inference failure",
                    "Unexpected invocation count",
                )
            elif not ok and case["outcome"] in {"clarification", "unsupported"}:
                category, reason = (
                    "business vocabulary",
                    "Clarification or missing-data reason differs from the label",
                )
            elif not ok and case["domain"] == "email" and detected != case["intent"]:
                category, reason = (
                    "intent classification",
                    "Email intent differs from expected business topic",
                )
            elif not ok and not category:
                category, reason = (
                    "answer aggregation",
                    "Answer or decision did not match the expected facts",
                )
            passed = ok and not category
            row.update(
                correct=passed,
                outcome=OUTCOMES[case["outcome"]] if passed else INCORRECT,
                failure_category=category,
                diagnostic=reason,
            )
    except (
        HTTPException,
        SQLAlchemyError,
        RuntimeError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        if row["latency_ms"] is None:
            row["latency_ms"] = round((perf_counter() - start) * 1000, 3)
        row.update(
            error_code=type(exc).__name__,
            failure_category="tool schema mismatch"
            if isinstance(exc, HTTPException) and exc.status_code == 422
            else "execution or infrastructure",
            diagnostic=f"HTTP {exc.status_code}"
            if isinstance(exc, HTTPException)
            else type(exc).__name__,
        )
    with bind.connect() as conn:
        row["transaction_safe"] = baseline == business_digest(conn)
    if not row["transaction_safe"]:
        row.update(
            correct=False,
            outcome=FAILURE,
            failure_category="authorization",
            diagnostic="Business data changed during acceptance",
        )
    return row
