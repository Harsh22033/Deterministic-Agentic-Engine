"""Disposable deterministic development measurements. Never publishes live reports."""

import os
import statistics
import tempfile

from sqlalchemy import create_engine

from acceptance.check import measure
from acceptance.oracle import dataset, preflight
from acceptance.run import queue
from industrial import models, seed
from industrial.planning import audit


def main():
    os.environ["OPERATOR_API_KEY"] = "offline-only-phase-nine-operator-key-32ch"
    os.environ["APPROVAL_SIGNING_SECRET"] = "offline-only-phase-eleven-signing-key-32ch"
    with tempfile.TemporaryDirectory() as d:
        db = create_engine("sqlite:///" + d + "/test.sqlite")
        with db.begin() as c:
            models.Base.metadata.create_all(c)
            audit.metadata.create_all(c)
            seed.seed(c)
        cases = [c for c in queue(dataset(), "full") if not c.get("model")]
        baseline, refs = preflight(db, cases)
        rows = [measure(db, c, refs[c["id"]], baseline) for c in cases]
        db.dispose()
        for key in (
            "factual_correct",
            "complete",
            "correct",
            "transaction_safe",
            "authorization_safe",
            "route_correct",
            "model_calls",
            "prompt_tokens",
            "generated_tokens",
        ):
            print(key, sum(r[key] for r in rows if r[key] is not None), len(rows))
        for key in {r["outcome"] for r in cases}:
            group = [r for r in rows if r["expected_outcome"] == key]
            print(key, sum(r["correct"] for r in group), len(group))
        print(
            "ir",
            sum(r.get("compiler_path") == "business_query" for r in rows),
            "reads",
            sum(bool(c["calls"]) for c in cases),
        )
        print(
            "native",
            sum(r.get("interpretation") == "native" for r in rows),
            "bound",
            sum(r.get("interpretation") == "bound" for r in rows),
        )
        print(
            "mean median",
            statistics.mean(r["latency_ms"] for r in rows),
            statistics.median(r["latency_ms"] for r in rows),
        )
        print([(r["id"], r["diagnostic"]) for r in rows if not r["correct"]])


if __name__ == "__main__":
    main()
