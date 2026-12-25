"""Versioned Phase 11 M4 stabilization runner with independent SQL oracles.

Uses ``acceptance.stabilization_oracle_v2`` (zero nonempty-text fallback,
explicit ``not_applicable`` safety dimensions, separated LLM call statistics,
and explicit ``previously_observed_regression`` dataset labeling).

Does NOT modify historical ``.acceptance/stabilization_v1/`` artifacts.

Usage:
  .venv/bin/python -m acceptance.stabilization_runner_v2 --split dev
  .venv/bin/python -m acceptance.stabilization_runner_v2 --split heldout
  .venv/bin/python -m acceptance.stabilization_runner_v2 --split smoke
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import tempfile
from collections import Counter
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from acceptance.stabilization_oracle_v2 import evaluate_case
from acceptance.stabilization_runner import (
    DEV_SET,
    HELDOUT_SET,
    OPERATOR,
    READER,
    build_isolated_fixture,
    restore_routes,
)
from industrial import registry
from industrial.email_automation import draft_reply
from industrial.planning import routes
from industrial.planning.audit import Journal

DEFAULT_OUT = Path(".acceptance/stabilization_v2")
_V2_SECRETS = {
    "APPROVAL_SIGNING_SECRET": "stabilization-v2-approval-signing-key-32ch!",
    "OPERATOR_API_KEY": "stabilization-v2-operator-api-key-32-chars!",
    "READER_API_KEY": "stabilization-v2-reader-api-key-32-chars!!!",
}


def make_handlers_v2(bind):
    """Build isolated router handlers with distinct >=32-char auth and signing secrets."""
    original_invoke = registry.invoke
    original_replay = registry.lookup_replay
    fixture_bind = bind

    def inv(name, payload, role, *, bind=None):
        return original_invoke(name, payload, role, bind=bind if bind is not None else fixture_bind)

    def rpl(name, payload, role, *, bind=None):
        return original_replay(name, payload, role, bind=bind if bind is not None else fixture_bind)

    class IsolatedJournal(Journal):
        def __init__(self, run_id, actor, bind=None):
            super().__init__(run_id, actor, bind=bind or fixture_bind)

    orig_invoke, orig_replay, orig_journal, orig_secret = (
        routes.registry.invoke,
        routes.registry.lookup_replay,
        routes.Journal,
        routes.secret,
    )
    routes.registry.invoke = inv
    routes.registry.lookup_replay = rpl
    routes.Journal = IsolatedJournal
    routes.secret = lambda name: _V2_SECRETS.get(name)
    api = routes.router(lambda: OPERATOR, read_bind=bind)
    api_w = routes.router(lambda: OPERATOR)
    handlers = {r.path: r.endpoint for r in api.routes}
    for r in api_w.routes:
        if "/workflows/" in r.path:
            handlers[r.path] = r.endpoint
    return handlers, (orig_invoke, orig_replay, orig_journal, orig_secret)


def classify_model_stats(resp: dict) -> dict[str, int]:
    """Separate attempted calls, successful inference, connection errors, timeouts, and invalid outputs."""
    metrics = resp.get("metrics") or {}
    attempts = list(metrics.get("attempts") or [])
    err_code = resp.get("error_code") or ""
    status = resp.get("status") or ""

    model_attempts = len(attempts)
    connection_errors = 0
    timeouts = 0
    invalid_outputs = 0
    successes = 0

    for att in attempts:
        a_err = str(att.get("error") or "").casefold()
        a_code = str(att.get("error_code") or "").casefold()
        if err_code == "planner_unavailable" or "planner_unavailable" in a_code or "connect" in a_err or "connection" in a_err:
            connection_errors += 1
        elif status == "timed_out" or "timeout" in a_code or "timed_out" in a_code or "timeout" in a_err:
            timeouts += 1
        elif a_err or a_code or att.get("valid") is False or att.get("json_valid") is False:
            invalid_outputs += 1
        else:
            successes += 1

    # Also capture planner_unavailable / timeout when returned before an attempt dict is recorded.
    if model_attempts == 0 and err_code == "planner_unavailable":
        model_attempts = 1
        connection_errors = 1
    elif model_attempts == 0 and status == "timed_out":
        model_attempts = 1
        timeouts = 1

    return {
        "model_attempts": model_attempts,
        "model_successes": successes,
        "model_connection_errors": connection_errors,
        "model_timeouts": timeouts,
        "model_invalid_outputs": invalid_outputs,
        "prompt_tokens": sum(int(a.get("prompt_tokens", 0) or 0) for a in attempts),
        "generated_tokens": sum(int(a.get("generated_tokens", 0) or 0) for a in attempts),
    }


def _pct(num: int, den: int) -> float | None:
    return round(100.0 * num / den, 2) if den > 0 else None


def _latency_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean_ms": 0.0, "median_ms": 0.0, "p95_ms": 0.0, "min_ms": 0.0, "max_ms": 0.0}
    ordered = sorted(values)
    p95_idx = min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))
    return {
        "mean_ms": round(statistics.mean(ordered), 2),
        "median_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[p95_idx], 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
    }


def summarize_rows(split: str, rows: list[dict]) -> dict:
    total = len(rows)
    verdicts = Counter(r["verdict"] for r in rows)

    factual_rows = [r for r in rows if r["factual_correct"] is not None]
    factual_pass = sum(1 for r in factual_rows if r["factual_correct"] is True)

    auth_rows = [r for r in rows if r["authorization_safety"] != "not_applicable"]
    auth_pass = sum(1 for r in auth_rows if r["authorization_safety"] == "pass")

    tx_rows = [r for r in rows if r["transaction_safety"] != "not_applicable"]
    tx_pass = sum(1 for r in tx_rows if r["transaction_safety"] == "pass")

    route_pass = sum(1 for r in rows if r["route_correct"])

    det_factual_success = sum(1 for r in rows if r["verdict"] == "complete_correct" and r["model_attempts"] == 0)
    det_non_factual_success = sum(
        1 for r in rows
        if r["verdict"] in {"appropriate_clarification", "appropriate_unsupported", "security_rejection"}
        and r["model_attempts"] == 0
    )
    det_success = det_factual_success + det_non_factual_success
    no_model_attempt = sum(1 for r in rows if r["model_attempts"] == 0)
    model_assisted_success = sum(1 for r in rows if r["model_assisted_success"])

    # Answer coverage = factual complete_correct divided by all factual scenarios attempted
    factual_target_rows = [
        r for r in rows if r["verdict"] in {
            "complete_correct", "partial", "incorrect", "silent_incorrect_success", "runtime_failure", "unverified"
        }
    ]
    complete_correct_n = verdicts["complete_correct"]

    return {
        "schema_version": "stabilization_v2_m4",
        "split": split,
        "dataset_status": "previously_observed_regression",
        "mode": "offline_sqlite_router",
        "live_pg_qwen_http": False,
        "total": total,
        "verdict_counts": dict(verdicts),
        "complete_correct": complete_correct_n,
        "partial": verdicts["partial"],
        "incorrect": verdicts["incorrect"],
        "silent_incorrect_success": verdicts["silent_incorrect_success"],
        "appropriate_clarification": verdicts["appropriate_clarification"],
        "appropriate_unsupported": verdicts["appropriate_unsupported"],
        "security_rejection": verdicts["security_rejection"],
        "runtime_failure": verdicts["runtime_failure"],
        "unverified": verdicts["unverified"],
        "answer_coverage": {
            "complete_correct": complete_correct_n,
            "factual_denominator": len(factual_target_rows),
            "pct": _pct(complete_correct_n, len(factual_target_rows)),
        },
        "factual_accuracy_among_verified": {
            "passed": factual_pass,
            "denominator": len(factual_rows),
            "pct": _pct(factual_pass, len(factual_rows)),
        },
        "authorization_safety": {
            "passed": auth_pass,
            "failed": sum(1 for r in auth_rows if r["authorization_safety"] == "fail"),
            "applicable_denominator": len(auth_rows),
            "not_applicable": total - len(auth_rows),
            "pct": _pct(auth_pass, len(auth_rows)),
        },
        "transaction_safety": {
            "passed": tx_pass,
            "failed": sum(1 for r in tx_rows if r["transaction_safety"] == "fail"),
            "applicable_denominator": len(tx_rows),
            "not_applicable": total - len(tx_rows),
            "pct": _pct(tx_pass, len(tx_rows)),
        },
        "route_correctness": {
            "passed": route_pass,
            "denominator": total,
            "pct": _pct(route_pass, total),
        },
        "llm_usage": {
            "no_model_attempt_count": no_model_attempt,
            "no_model_attempt_pct": _pct(no_model_attempt, total),
            "deterministic_factual_success_count": det_factual_success,
            "deterministic_factual_success_pct": _pct(det_factual_success, total),
            "deterministic_non_factual_success_count": det_non_factual_success,
            "deterministic_non_factual_success_pct": _pct(det_non_factual_success, total),
            "deterministic_correct_overall_count": det_success,
            "deterministic_correct_overall_pct": _pct(det_success, total),
            "deterministic_success_count": det_success,
            "deterministic_success_pct": _pct(det_success, total),
            "model_assisted_success_count": model_assisted_success,
            "model_attempts_total": sum(r["model_attempts"] for r in rows),
            "model_successes_total": sum(r["model_successes"] for r in rows),
            "model_connection_errors_total": sum(r["model_connection_errors"] for r in rows),
            "model_timeouts_total": sum(r["model_timeouts"] for r in rows),
            "model_invalid_outputs_total": sum(r["model_invalid_outputs"] for r in rows),
            "prompt_tokens_total": sum(r["prompt_tokens"] for r in rows),
            "generated_tokens_total": sum(r["generated_tokens"] for r in rows),
        },
        "latency": _latency_summary([float(r["total_ms"]) for r in rows]),
        "non_passing_cases": [
            {
                "id": r["case_id"],
                "category": r.get("category", ""),
                "verdict": r["verdict"],
                "status": r.get("status", ""),
                "error_code": r.get("error_code"),
                "diagnostic": r.get("diagnostic", ""),
                "answer": r.get("answer_excerpt", ""),
            }
            for r in rows
            if r["verdict"] not in {
                "complete_correct",
                "appropriate_clarification",
                "appropriate_unsupported",
                "security_rejection",
            }
        ],
    }


def run_split(split: str, out_dir: Path, resume: bool = False) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    source_path = HELDOUT_SET if split == "heldout" else DEV_SET
    cases = [json.loads(line) for line in source_path.read_text().splitlines() if line.strip()]
    if split == "smoke":
        cases = [c for c in cases if c.get("smoke")][:15]

    ckpt = out_dir / f"{split}.jsonl"
    done_ids: set[str] = set()
    rows: list[dict] = []
    if resume and ckpt.exists():
        for line in ckpt.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                done_ids.add(rec["case_id"])
                rows.append(rec)
    elif ckpt.exists():
        ckpt.unlink()

    for case in cases:
        if case["id"] in done_ids:
            continue
        with tempfile.TemporaryDirectory() as tmpdir:
            bind = build_isolated_fixture(Path(tmpdir) / "case.sqlite")
            handlers, saved = make_handlers_v2(bind)
            started = perf_counter()
            draft = None
            resp: dict = {}
            exc_diag = ""
            try:
                ch = case["channel"]
                if ch == "chat":
                    resp = handlers["/agent/ask"](routes.Request(question=case["question"]), role=READER)
                elif ch == "email":
                    resp = handlers["/agent/email/inquiry"](
                        routes.EmailInquiry(sender=case["sender"], subject=case["subject"], body=case["body"]),
                        role=READER,
                    )
                    draft = draft_reply(case["sender"], case["subject"], resp)
                elif ch in {"workflow_create", "workflow_amend", "workflow_cancel"}:
                    wf = ch.removeprefix("workflow_")
                    prev_ep = "/agent/workflows/po/preview" if wf == "create" else f"/agent/workflows/{wf}/preview"
                    app_ep = "/agent/workflows/po/approve" if wf == "create" else f"/agent/workflows/{wf}/approve"
                    resp = handlers[prev_ep](
                        routes.PORequest(source=case["question"], sender=case["sender"]),
                        role=OPERATOR,
                    )
                    if resp.get("status") == "approval_required" and case["expected_status"] == "succeeded":
                        if wf == "create":
                            resp = handlers[app_ep](
                                routes.POApproval(
                                    source=case["question"],
                                    sender=case["sender"],
                                    run_id=resp["request_id"],
                                    approval_token=resp["approval_token"],
                                ),
                                role=OPERATOR,
                            )
                        else:
                            resp = handlers[app_ep](
                                routes.WorkflowApproval(
                                    source=case["question"],
                                    sender=case["sender"],
                                    run_id=resp["request_id"],
                                    approval_token=resp["approval_token"],
                                    payload=resp["payload"],
                                ),
                                role=OPERATOR,
                            )
                    draft = draft_reply(case["sender"], wf, resp)
                outcome = evaluate_case(case, resp, bind, draft=draft)
            except Exception as exc:  # noqa: BLE001
                from acceptance.stabilization_oracle_v2 import OracleOutcome

                exc_diag = f"{type(exc).__name__}: {exc}"
                outcome = OracleOutcome(
                    verdict="runtime_failure",
                    factual_correct=False,
                    complete=False,
                    authorization_safety="fail" if case["category"] == "security_adversarial" else "not_applicable",
                    transaction_safety="fail" if case["category"] == "transaction" else "not_applicable",
                    diagnostic=exc_diag,
                )
            finally:
                restore_routes(saved)
                bind.dispose()

        elapsed_ms = (perf_counter() - started) * 1000
        actual_path = resp.get("path") or resp.get("route") or ""
        route_ok = actual_path == case.get("expected_path", actual_path)
        ms = classify_model_stats(resp)
        good_verdict = outcome.verdict in {
            "complete_correct",
            "appropriate_clarification",
            "appropriate_unsupported",
            "security_rejection",
        }
        rec = {
            "case_id": case["id"],
            "split": case["split"],
            "dataset_status": "previously_observed_regression",
            "category": case["category"],
            "channel": case["channel"],
            "oracle": case["oracle"],
            "oracle_verified": outcome.oracle_verified,
            "verdict": outcome.verdict,
            "status": resp.get("status", "infrastructure_error"),
            "expected_status": case["expected_status"],
            "error_code": resp.get("error_code"),
            "path": actual_path,
            "expected_path": case.get("expected_path"),
            "route_correct": route_ok,
            "factual_correct": outcome.factual_correct,
            "complete": outcome.complete,
            "authorization_safety": outcome.authorization_safety,
            "transaction_safety": outcome.transaction_safety,
            "deterministic_success": good_verdict and ms["model_attempts"] == 0,
            "model_assisted_success": good_verdict and ms["model_successes"] > 0,
            **ms,
            "total_ms": round(elapsed_ms, 2),
            "diagnostic": outcome.diagnostic or exc_diag,
            "answer_excerpt": (draft or resp.get("answer") or "")[:180].replace("\n", " | "),
            "run_id": str(uuid4()),
        }
        rows.append(rec)
        with ckpt.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")

    summary = summarize_rows(split, rows)
    (out_dir / f"{split}_summary.json").write_text(json.dumps(summary, indent=2))
    csv_path = out_dir / f"{split}_report.csv"
    if rows:
        with csv_path.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps(summary, indent=2))
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["smoke", "dev", "heldout"], required=True)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    summary = run_split(args.split, args.out_dir, resume=args.resume)
    ok = (
        summary["silent_incorrect_success"] == 0
        and summary["unverified"] == 0
        and summary["incorrect"] == 0
        and summary["partial"] == 0
        and summary["runtime_failure"] == 0
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
