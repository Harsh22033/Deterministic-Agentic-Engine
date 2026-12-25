"""One-query, database-free local planner diagnostic."""

import json
import sys
from threading import Event

from .local import propose
from .plan import Invalid, validate


def main():
    if len(sys.argv) < 2:
        raise SystemExit('Usage: python -m industrial.planning.diagnostic "question"')
    question = " ".join(sys.argv[1:])
    metrics = {}
    try:
        plan = propose(question, metrics, Event())
        validate(plan, question)
        result = {
            "status": "validated",
            "plan": plan.model_dump(by_alias=True),
            "metrics": metrics,
        }
    except Invalid as exc:
        result = {"status": "failed", "error_code": str(exc), "metrics": metrics}
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["status"] == "validated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
