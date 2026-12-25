"""Live, gated evaluation on the dedicated seeded test database."""

import hashlib
import json
import os
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from statistics import mean, median
from threading import Event, Thread
from uuid import uuid4

import httpx
import psutil
from sqlalchemy import select

from industrial.db import TEST, engine
from industrial.registry import invoke
from industrial.schemas import Role

from . import audit
from .execution import run
from .local import HOME, LOCK, MODEL, SERVER, props
from .plan import read_tool

HERE = Path(__file__).parent
CASES = [json.loads(line) for line in (HERE / "cases.jsonl").read_text().splitlines()]
ROLE = Role(actor="phase3-evaluation", permissions={"read"})


def canonical(tool, args):
    parsed = read_tool(tool).input.model_validate(args)
    return tool, json.dumps(parsed.model_dump(mode="json"), sort_keys=True)


def grade(case, out, bind):
    """Compare call multisets after reference resolution, then independently re-read facts."""
    plan = out.get("plan", {})
    decision = plan.get("decision")
    attempts = out["metrics"].get("attempts", [])
    scores = {
        "status": out["status"],
        "error": out.get("error_code"),
        "metrics": out["metrics"],
        "decision": decision,
        "selection": False,
        "arguments": False,
        "success": False,
        "answer_correctness": False,
        "candidate_tool_recall": None,
        "intent_coverage": None,
        "requirements_coverage": None,
        "decision_contract": decision in {"execute", "clarify", "unsupported", "forbidden"}
        and bool(plan.get("tasks")) == (decision == "execute"),
    }
    expected_tools = {name for alternative in case.get("alternatives", []) for name, _ in alternative}
    candidates = set(out.get("candidate_tools", []))
    if expected_tools:
        scores["candidate_tool_recall"] = expected_tools <= candidates
    if case.get("expected_intents"):
        executed_calls = list(out.get("evidence", {}).values())
        matched = sum(
            any(
                call.get("tool") in intent.get("tools", [intent["tool"]])
                and call.get("arguments", {}).get(intent["identifier_field"]) == intent["identifier"]
                for call in executed_calls
            )
            for intent in case["expected_intents"]
        )
        scores["intent_coverage"] = matched / len(case["expected_intents"])
    requirements = case.get("full_requirements")
    if requirements:
        evidence = list(out.get("evidence", {}).values())
        called_tools = {row.get("tool") for row in evidence}
        covered = set(requirements.get("required_tools", [])) <= called_tools
        for tool_name, fields in requirements.get("outputs", {}).items():
            tool_rows = [row for row in evidence if row.get("tool") == tool_name]
            if not tool_rows:
                covered = False
                continue
            for row in tool_rows:
                values = row.get("data")
                values = values if isinstance(values, list) else [values]
                if not values or any(
                    not isinstance(value, dict) or not set(fields) <= value.keys()
                    for value in values
                ):
                    covered = False
        line_fields = set(requirements.get("line_outputs", []))
        if line_fields:
            batch_rows = [
                row for row in evidence
                if row.get("tool") == "check_order_inventory_sufficiency"
            ]
            if not batch_rows:
                covered = False
            for row in batch_rows:
                data = row.get("data")
                lines = data.get("lines") if isinstance(data, dict) else None
                if not isinstance(lines, list) or not lines or any(
                    not isinstance(item, dict) or not line_fields <= item.keys()
                    for item in lines
                ):
                    covered = False
        scores["requirements_coverage"] = covered
    scores["retry_count"] = max(0, len(attempts) - 1)
    scores["token_usage"] = sum(
        attempt.get("prompt_tokens", 0) + attempt.get("generated_tokens", 0)
        for attempt in attempts
    )
    if attempts:
        scores.update(
            first_json=attempts[0]["json_valid"],
            final_json=attempts[-1]["json_valid"],
            first_valid=bool(attempts[0].get("valid")),
            valid_plan=bool(attempts[-1].get("valid")),
        )
    if case["decision"] != "execute":
        ok = out["status"] == decision == case["decision"] and not out["evidence"]
        scores.update(
            selection=ok,
            arguments=None,
            success=ok and scores["decision_contract"] and scores["requirements_coverage"] is not False,
            answer_correctness=ok and scores["decision_contract"],
        )
        return scores
    tasks = plan.get("tasks", [])
    task_ids = [task.get("id") for task in tasks]
    declared = set(task_ids)
    dependencies_valid = all(
        len(set(task.get("dependencies", []))) == len(task.get("dependencies", []))
        and set(task.get("dependencies", [])) <= declared
        for task in tasks
    )
    try:
        TopologicalSorter(
            {task.get("id"): task.get("dependencies", []) for task in tasks}
        ).static_order()
        acyclic = True
    except CycleError:
        acyclic = False
    scores["valid_dag"] = bool(
        decision == "execute"
        and 0 < len(tasks) <= 8
        and len(declared) == len(tasks)
        and dependencies_valid
        and acyclic
    )
    # References must point to declared direct dependencies. The live run has
    # already passed deterministic full-DAG validation before dispatch.
    edges = {
        (task["id"], dep) for task in tasks for dep in task.get("dependencies", [])
    }
    refs = {
        (task["id"], int(value["$ref"].split(".", 1)[0]))
        for task in tasks
        for value in task.get("arguments", {}).values()
        if isinstance(value, dict) and "$ref" in value
    }
    by_id = {task["id"]: task for task in tasks}
    required_edges = case.get("required_dependencies", [])
    required_covered = all(
        any(
            task.get("tool") == dependent_tool
            and any(by_id.get(dep, {}).get("tool") == source_tool for dep in task.get("dependencies", []))
            for task in tasks
        )
        for dependent_tool, source_tool in required_edges
    )
    scores["dependency_accuracy"] = bool(refs <= edges and required_covered)
    names = sorted(task["tool"] for task in tasks)
    evidence = list(out["evidence"].values())
    actual = sorted(canonical(r["tool"], r["arguments"]) for r in evidence)
    for expected in case["alternatives"]:
        if names != sorted(name for name, _ in expected):
            continue
        scores["selection"] = True
        if not scores["dependency_accuracy"]:
            continue
        if actual != sorted(canonical(*call) for call in expected):
            continue
        scores["arguments"] = True
        if out["status"] != "succeeded":
            continue
        for row in evidence:
            check = invoke(row["tool"], row["arguments"], ROLE, bind=bind)
            if check.error or check.model_dump(mode="json")["data"] != row["data"]:
                break
            if any(
                str(v) not in out["answer"]
                for item in (
                    row["data"] if isinstance(row["data"], list) else [row["data"]]
                )
                for v in item.values()
                if v is not None
            ):
                break
        else:
            scores["success"] = True
            scores["answer_correctness"] = True
            if scores["requirements_coverage"] is False:
                scores["success"] = False
            break
    return scores


def adequate(rows):
    return (
        len(rows) == 10
        and sum(r["success"] for r in rows) >= 8
        and all(r["success"] for r in rows[7:])
        and all(r.get("valid_dag") for r in rows[:7])
        and all(r.get("valid_plan") for r in rows[:9])
        and all(r.get("dependency_accuracy", True) for r in rows[:7])
    )


def summarize(rows):
    result = {"n": len(rows)}
    for key in (
        "first_json",
        "final_json",
        "first_valid",
        "valid_plan",
        "valid_dag",
        "dependency_accuracy",
        "selection",
        "arguments",
        "success",
        "answer_correctness",
        "candidate_tool_recall",
        "intent_coverage",
        "requirements_coverage",
        "decision_contract",
    ):
        values = [r[key] for r in rows if r.get(key) is not None]
        if values:
            result[key] = {
                "correct": sum(values),
                "n": len(values),
                "rate": round(mean(values), 4),
            }
    for key in ("server_rss", "combined_rss", "client_rss"):
        result["peak_" + key] = max(r[key] for r in rows)
    result["min_available_bytes"] = min(r["min_available_bytes"] for r in rows)
    result["retry_count"] = {
        "total": sum(r.get("retry_count", 0) for r in rows),
        "mean": mean([r.get("retry_count", 0) for r in rows]),
    }
    result["token_usage"] = {
        "total": sum(r.get("token_usage", 0) for r in rows),
        "mean": mean([r.get("token_usage", 0) for r in rows]),
    }
    attempts = [a for r in rows for a in r["metrics"].get("attempts", [])]
    for source, keys in [
        ([r["metrics"] for r in rows], ["planning_ms", "execution_ms", "total_ms"]),
        (
            attempts,
            [
                "prompt_ms",
                "prompt_n",
                "prompt_tokens",
                "prompt_per_second",
                "predicted_ms",
                "predicted_per_second",
                "generated_tokens",
            ],
        ),
    ]:
        for key in keys:
            sample = [a[key] for a in source if key in a]
            if sample:
                result[key] = {
                    "n": len(sample),
                    "median": median(sample),
                    "mean": mean(sample),
                    "maximum": max(sample),
                }
    return result


def measure(case, server, bind):
    me = psutil.Process()
    stop = Event()
    samples = []

    def sample():
        while True:
            current, local = server.memory_info().rss, me.memory_info().rss
            samples.append(
                (current, local, current + local, psutil.virtual_memory().available)
            )
            if stop.wait(0.05):
                return

    monitor = Thread(target=sample)
    monitor.start()
    try:
        out = run(case["question"], ROLE, bind=bind)
    finally:
        stop.set()
        monitor.join()
    if not samples or not server.is_running():
        raise RuntimeError("Lost model server during sampling")
    scores = grade(case, out, bind)
    for i, key in enumerate(("server_rss", "client_rss", "combined_rss")):
        scores[key] = max(x[i] for x in samples)
    scores["min_available_bytes"] = min(x[3] for x in samples)
    scores["run_id"] = out["run_id"]
    return scores


def evaluate(stage):
    if (
        stage not in ("pilot", "evaluate")
        or len(CASES) != 81
        or len({c["id"] for c in CASES}) != 81
    ):
        raise ValueError("Invalid stage or suite")
    server = psutil.Process(int((HOME / "pid").read_text()))
    binary = HOME / ("llama-" + LOCK["llama_cpp_revision"]) / "build/bin/llama-server"
    if Path(server.exe()) != binary or str(MODEL) not in server.cmdline():
        raise RuntimeError("Use the pinned phase3.sh serve process")
    with httpx.Client(base_url=SERVER, trust_env=False) as client:
        ctx = props(client)
    audit.ready(TEST)
    bind = engine(TEST)
    config = {
        "lock": LOCK,
        "context": ctx,
        "budget": int(os.getenv("IAE_OUTPUT_TOKENS", "512")),
        "source": hashlib.sha256(
            b"".join(
                p.read_bytes()
                for p in sorted(
                    [
                        *HERE.glob("*.py"),
                        HERE / "cases.jsonl",
                        HERE.parent / "registry.py",
                        HERE.parent / "queries.py",
                        HERE.parent / "schemas.py",
                    ]
                )
            )
        ).hexdigest(),
    }
    folder = Path(".phase3")
    folder.mkdir(exist_ok=True)
    key = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
    marker = folder / (key + ".suite")
    if not marker.exists() or os.getenv("IAE_NEW_SUITE") == "1":
        marker.write_text(str(uuid4()))
    suite = marker.read_text().strip()
    with bind.connect() as c:
        existing = dict(
            c.execute(
                select(audit.evaluations.c.case_id, audit.evaluations.c.scores).where(
                    audit.evaluations.c.suite == suite
                )
            ).all()
        )
    rows = []
    path = folder / (suite + ".json")
    for case in CASES:
        if len(rows) == 10:
            if not adequate(rows):
                raise SystemExit(
                    "Pilot gate failed. Review the report before a new pilot."
                )
            if stage == "pilot":
                break
        cid = case["id"]
        if cid in existing:
            row = existing[cid]
        else:
            row = measure(case, server, bind)
            if row["error"] in (
                "wrong_local_server",
                "context_overflow",
                "invalid_budget",
                "truncated",
                "local_runtime_error",
                "template_mismatch",
                "execution_error",
            ):
                print(cid, row, flush=True)
                raise SystemExit(
                    "Runtime failure. Inspect the planner run, correct the configuration and resume."
                )
            audit.score(row["run_id"], suite, cid, row)
        rows.append(row)
        print(cid, row["status"], row["success"], row["error"], flush=True)
        report = {
            "config": config,
            "suite": suite,
            "results": dict(zip([r["id"] for r in CASES], rows)),
            "summary": summarize(rows),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, indent=2))
        tmp.replace(path)
        if len(rows) in (10, len(CASES)):
            print(path, json.dumps(report["summary"], indent=2), flush=True)


if __name__ == "__main__":
    evaluate(sys.argv[1])
