"""Compare local planner prompt variants without requiring PostgreSQL."""

import json
import time
from threading import Event

import httpx

from .local import SERVER, generate
from .plan import Invalid, decode, safe_plan, validate

QUESTION = (
    "Find all parts required for SO-0036 and check whether the available "
    "inventory is sufficient to fulfil the order."
)
VARIANTS = ("current", "structured", "examples")


def run_experiments():
    rows = []
    with httpx.Client(base_url=SERVER, trust_env=False) as client:
        for variant in VARIANTS:
            attempt = {"json_valid": False}
            started = time.perf_counter()
            row = {"variant": variant, "fully_correct": False}
            try:
                raw = generate(
                    client,
                    QUESTION,
                    attempt,
                    time.monotonic() + 300,
                    Event(),
                    prompt_variant=variant,
                )
                plan = decode(raw, attempt)
                attempt["structured_plan"] = safe_plan(plan)
                row["decision"] = plan.decision
                row["task_count"] = len(plan.tasks)
                row["plan"] = safe_plan(plan)
                row["fully_correct"] = (
                    plan.decision == "execute"
                    and len(plan.tasks) == 1
                    and plan.tasks[0].tool == "check_order_inventory_sufficiency"
                    and plan.tasks[0].arguments == {"order_id": "SO-0036"}
                )
                validate(plan, QUESTION)
                row["plan_valid"] = True
            except Invalid as exc:
                row["plan_valid"] = False
                row["validation_error"] = str(exc)
            except httpx.HTTPError:
                row["plan_valid"] = False
                row["validation_error"] = "local_model_unavailable"
            row["wall_ms"] = round((time.perf_counter() - started) * 1000, 3)
            for key in (
                "json_valid",
                "context",
                "prompt_tokens",
                "generated_tokens",
                "truncated",
                "prompt_ms",
                "prompt_per_second",
                "predicted_ms",
                "predicted_per_second",
            ):
                if key in attempt:
                    row[key] = attempt[key]
            rows.append(row)
    return {
        "question": QUESTION,
        "fan_out_supported": False,
        "variants": rows,
        "note": "One live sample per variant; repeat in fresh and warm server states before drawing latency conclusions.",
    }


if __name__ == "__main__":
    print(json.dumps(run_experiments(), indent=2))
