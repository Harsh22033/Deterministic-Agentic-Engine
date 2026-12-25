"""Offline labeled checks for deterministic routing quality and latency."""

import argparse
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import mean, median
from time import perf_counter

from industrial.planning.local import candidate_tools
from industrial.routing import classify

CASES = [
    json.loads(line)
    for line in (Path(__file__).with_name("routing_cases.jsonl")).read_text().splitlines()
]


def evaluate_routing():
    initialization_started = perf_counter()
    classify("list all customers")
    initialization_ms = (perf_counter() - initialization_started) * 1000
    rows = []
    for case in CASES:
        started = perf_counter()
        result = classify(case["question"])
        elapsed_ms = (perf_counter() - started) * 1000
        checks = {
            "path": result.path == case["path"],
            "operation": result.operation == case["operation"],
            "entity": result.entity == case["entity"],
        }
        if case.get("tool"):
            actual_tool = result.tool or (
                result.intents[0].tool if len(result.intents) == 1 else None
            )
            checks["tool"] = actual_tool == case["tool"]
        if case.get("intents"):
            actual = [
                {"tool": intent.tool, "arguments": intent.arguments}
                for intent in result.intents
            ]
            checks["intent_coverage"] = actual == case["intents"]
        if case.get("candidate_tools"):
            checks["candidate_tool_recall"] = set(case["candidate_tools"]) <= candidate_tools(case["question"])
        if case.get("arguments"):
            actual_arguments = result.arguments or (
                result.intents[0].arguments if len(result.intents) == 1 else {}
            )
            def normalize(value):
                if isinstance(value, (date, Decimal)):
                    return str(value.isoformat() if isinstance(value, date) else value)
                return value

            checks["arguments"] = all(
                normalize(actual_arguments.get(key)) == normalize(value)
                for key, value in case["arguments"].items()
            )
        rows.append(
            {
                "id": case["id"],
                "correct": all(checks.values()),
                "checks": checks,
                "elapsed_ms": elapsed_ms,
            }
        )
    latencies = [row["elapsed_ms"] for row in rows]
    return {
        "cases": rows,
        "total": len(rows),
        "correct": sum(row["correct"] for row in rows),
        "accuracy": sum(row["correct"] for row in rows) / len(rows),
        "latency_ms_mean": mean(latencies),
        "latency_ms_median": median(latencies),
        "latency_ms_max": max(latencies),
        "classifier_initialization_ms": initialization_ms,
        "kind": "deterministic offline routing only; no model or PostgreSQL result scoring",
    }


def main():
    parser = argparse.ArgumentParser(description="Evaluate deterministic intent routing cases")
    parser.add_argument("--output", help="Optional JSON report path")
    args = parser.parse_args()
    report = evaluate_routing()
    rendered = json.dumps(report, indent=2, default=str)
    if args.output:
        Path(args.output).write_text(rendered + "\n")
    print(rendered)
    return 0 if report["correct"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
