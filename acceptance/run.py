"""Functional v1 CLI. No configurable target database, model or credentials."""

import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from sqlalchemy.exc import SQLAlchemyError

from industrial.db import TEST, engine, secret
from industrial.planning.audit import ready
from industrial.planning.comparative_eval import FixtureMismatch, atomic
from industrial.planning.local import LOCK, MODEL, SERVER, props

from .check import measure
from .oracle import DATA, dataset, preflight

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / ".acceptance" / "v1"


def fingerprint(digest, refs):
    identity = hashlib.sha256(
        json.dumps(
            [
                digest,
                refs,
                LOCK,
                os.getenv("IAE_PLANNING_TIMEOUT", "90"),
                os.getenv("IAE_OUTPUT_TOKENS", "512"),
            ],
            sort_keys=True,
        ).encode()
    )
    for path in [
        DATA,
        BASE / "industrial/business_terms.json",
        *sorted((BASE / "industrial").rglob("*.py")),
        *sorted(DATA.parent.glob("*.py")),
    ]:
        identity.update(path.relative_to(BASE).as_posix().encode())
        identity.update(path.read_bytes())
    return identity.hexdigest()


def verify_model():
    with MODEL.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != LOCK["sha256"]:
            raise RuntimeError("Pinned Qwen checksum mismatch")
    with httpx.Client(base_url=SERVER, trust_env=False) as client:
        return props(client)


def queue(cases, stage):
    smoke = sorted((r for r in cases if r["smoke"]), key=lambda r: bool(r.get("model")))
    remaining = [r for r in cases if not r["smoke"] and r["split"] == "development"]
    deterministic = [r for r in remaining if not r.get("model")]
    models = [r for r in remaining if r.get("model")]
    held = [r for r in cases if r["split"] == "held_out"]
    return {
        "smoke": smoke,
        "deterministic": deterministic,
        "model": models,
        "full": smoke + deterministic + models,
        "held-out": sorted(held, key=lambda r: bool(r.get("model"))),
    }[stage]


def save(folder, report):
    report["updated"] = datetime.now(UTC).isoformat()
    text = json.dumps(report, ensure_ascii=False, default=str, allow_nan=False)
    atomic(folder / "report.json", text)
    rows = json.loads(text)["rows"]
    if rows:
        out = io.StringIO()
        writer = csv.DictWriter(
            out, fieldnames=sorted(set().union(*(r.keys() for r in rows)))
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    k: json.dumps(v, ensure_ascii=False)
                    if isinstance(v, (dict, list))
                    else v
                    for k, v in row.items()
                }
            )
        atomic(folder / "report.csv", out.getvalue())


def load(folder):
    report = json.loads((folder / "report.json").read_text())
    if (
        report["database"] != TEST
        or report["run_id"] != folder.name
        or report["version"] != "functional_v1"
    ):
        raise ValueError("Incompatible acceptance report")
    return report


def validate_resume(report, cases, identity):
    if report["identity"] != identity:
        raise ValueError(
            "Code, settings, or SQL fixtures changed. Start a new smoke run with --new."
        )
    expected = {c["id"]: c for c in cases}
    seen = set()
    for row in report["rows"]:
        key = row["id"]
        if (
            key not in expected
            or key in seen
            or row["split"] != expected[key]["split"]
            or row["expected_path"] != expected[key]["path"]
            or row["expected_intent"] != expected[key]["intent"]
            or row["expected_outcome"] != expected[key]["outcome"]
            or row["smoke"] != expected[key]["smoke"]
        ):
            raise ValueError("Unexpected or duplicate result")
        if not row["transaction_safe"]:
            raise RuntimeError(
                "Business change detected. Review before starting a new run."
            )
        seen.add(key)
    return seen


def diagnostics(report):
    failures = [r for r in report["rows"] if not r["correct"]]
    print(
        report["run_id"],
        report["status"],
        len(report["rows"]),
        "recorded,",
        len(failures),
        "failed",
    )
    if report.get("blocker"):
        print(report["blocker"])
    for r in failures:
        print(r["id"], r["query"], r["failure_category"], r["diagnostic"], flush=True)
        print(
            "  route",
            r["expected_path"],
            "->",
            r["actual_path"],
            "tools",
            r["tools"],
            "request",
            r["request_id"],
        )
    return int(bool(failures) or report["status"] != "completed")


def launch(args):
    cases = dataset()
    if args.stage == "diagnostics":
        folder = None
        try:
            run_id = args.run or UUID((ROOT / "latest").read_text().strip())
            folder = ROOT / str(run_id)
            return diagnostics(load(folder))
        except FileNotFoundError:
            if folder is not None:
                raise SystemExit(
                    f"diagnostics unavailable: no completed acceptance run at {folder}. "
                    "Run 'preflight' then 'smoke --new' first."
                ) from None
            raise SystemExit(
                "diagnostics unavailable: no acceptance run has completed preflight. "
                "Run '.venv/bin/python -m acceptance.run preflight' first, then "
                "'.venv/bin/python -m acceptance.run smoke --new'."
            ) from None
    ready(TEST)
    bind = engine(TEST)
    if bind.dialect.name != "postgresql" or bind.url.database != TEST:
        raise RuntimeError("Expected industrial_agent_test on PostgreSQL")
    digest, refs = preflight(bind, cases)
    print(f"{TEST} · {len(refs)} scenario fixtures verified", flush=True)
    if args.stage == "preflight":
        return 0
    if any(
        c.get("scenario") in {"reader", "valid"} for c in queue(cases, args.stage)
    ) and not secret("APPROVAL_SIGNING_SECRET"):
        raise RuntimeError("Missing private PO preview signing configuration")
    identity = fingerprint(digest, refs)
    latest = ROOT / "latest"
    if args.new or (not args.run and not latest.exists()):
        if args.stage == "held-out":
            raise RuntimeError(
                "Complete the development run before held-out validation"
            )
        uid = str(uuid4())
        folder = ROOT / uid
        folder.mkdir(mode=0o700)
        report = {
            "version": "functional_v1",
            "database": TEST,
            "run_id": uid,
            "identity": identity,
            "model": LOCK["file"],
            "rows": [],
            "status": "planned",
            "business_digest": digest,
        }
        save(folder, report)
        atomic(latest, uid)
    else:
        folder = ROOT / str(args.run or UUID(latest.read_text().strip()))
        report = load(folder)
    seen = validate_resume(report, cases, identity)
    selected = queue(cases, args.stage)
    if args.stage == "held-out":
        if not {c["id"] for c in queue(cases, "full")} <= seen:
            raise RuntimeError("Incomplete development run")
        freeze = ROOT / "held-out.freeze"
        if freeze.exists() and freeze.read_text() != report["run_id"]:
            raise RuntimeError(
                "Functional v1 held-out already opened. Use a new dataset version."
            )
        atomic(freeze, report["run_id"])
    report.update(
        stage=args.stage,
        status="running",
        target_ids=[r["id"] for r in selected],
        blocker=None,
    )
    print("Run", folder, flush=True)
    save(folder, report)
    verified = False
    try:
        attempts = report.setdefault("started", {})
        for number, case in enumerate(selected, 1):
            if case["id"] in seen:
                continue
            print(f"{number}/{len(selected)} {case['id']} {case['domain']}", flush=True)
            if case.get("model") and not verified:
                context = verify_model()
                if context != report.get("context", context):
                    raise RuntimeError("Qwen context changed")
                report["context"] = context
                verified = True
            key = case["id"]
            if attempts.get(key, 0) >= 2:
                raise RuntimeError(
                    f"{key} already interrupted twice. Inspect the run before proceeding."
                )
            attempts[key] = attempts.get(key, 0) + 1
            report["active"] = key
            save(folder, report)
            row = measure(bind, case, refs[case["id"]], digest)
            report["rows"].append(row)
            report["active"] = None
            save(folder, report)
            print(row["outcome"], row["error_code"] or "", flush=True)
            if not row["transaction_safe"]:
                raise RuntimeError(
                    "Business data changed. Stop and review the test database."
                )
        report.update(status="completed", active=None)
    except (
        OSError,
        httpx.HTTPError,
        SQLAlchemyError,
        RuntimeError,
        ValueError,
        KeyboardInterrupt,
    ) as exc:
        report.update(
            status="interrupted" if isinstance(exc, KeyboardInterrupt) else "blocked",
            blocker=type(exc).__name__,
        )
        raise
    finally:
        save(folder, report)
    return int(
        any(
            not row["correct"]
            for row in report["rows"]
            if row["id"] in report["target_ids"]
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage",
        choices=[
            "preflight",
            "smoke",
            "deterministic",
            "model",
            "full",
            "held-out",
            "diagnostics",
        ],
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--run", type=UUID)
    group.add_argument("--new", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True)
    try:
        with (ROOT / "runner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return launch(args)
    except (FixtureMismatch, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except (SQLAlchemyError, httpx.HTTPError, OSError) as exc:
        raise SystemExit(
            f"{args.stage} unavailable ({type(exc).__name__}). Check the test database, run ID, local model and runner lock."
        ) from None


if __name__ == "__main__":
    raise SystemExit(main())
