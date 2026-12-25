"""Isolated HTTP audit. No write route, test credential or journal shared with the main service."""

import argparse
import asyncio
import csv
import hashlib
import json
import os
import resource
import secrets
import statistics
import tempfile
import time
from contextlib import contextmanager
from math import ceil
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine, event

from acceptance.audit_score import prepare, score
from acceptance.oracle import business_digest
from industrial import api, db, models, seed
from industrial.email_automation import draft_reply
from industrial.planning import audit, local, routes
from industrial.planning.comparative_eval import usage
from industrial.planning.plan import Invalid, policy

DATA = Path(__file__).with_name("audit_v1.jsonl")
SHA = "8760c73b3d4926a86796f77f4dde1dd789d2a9aa28b9b3928e206768cdb320ec"
ROOT = Path(".acceptance/audit-v1")


def cases():
    if hashlib.sha256(DATA.read_bytes()).hexdigest() != SHA:
        raise ValueError("Frozen dataset changed")
    return [json.loads(s) for s in DATA.read_text().splitlines()]


def revision():
    h = hashlib.sha256()
    for path in sorted(
        [
            *Path("industrial").rglob("*.py"),
            *Path("industrial").glob("*.json"),
            Path("streamlit_app.py"),
            *Path("acceptance").glob("*.py"),
        ]
    ):
        h.update(path.read_bytes())
    return h.hexdigest()


def save(p, obj):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, default=str, ensure_ascii=False))
    tmp.replace(p)


@contextmanager
def measure_stages(trace):
    """Time calls in this single-request audit process. Never replace tool results."""
    from functools import wraps
    from threading import Lock

    from industrial import business_query, registry
    from industrial.planning import execution

    lock = Lock()
    originals = []

    def timed(fn, field):
        @wraps(fn)
        def measured(*args, **kwargs):
            start = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                with lock:
                    trace[field] = (
                        trace.get(field, 0) + (time.perf_counter() - start) * 1000
                    )

        return measured

    try:
        for module, name, field in [
            (routes, "classify", "interpret_ms"),
            (routes, "classify_email", "interpret_ms"),
            (execution, "classify", "interpret_ms"),
            (business_query, "interpret_query", "ir_ms"),
            (business_query, "compile_query", "compile_ms"),
            (execution, "validate", "validation_ms"),
            (routes, "validate", "validation_ms"),
            (local, "validate", "validation_ms"),
            (execution, "answer", "render_ms"),
            (routes, "customer_order_reply", "scoped_reply_ms"),
            (registry, "invoke", "tool_ms"),
        ]:
            original = getattr(module, name)
            originals.append((module, name, original))
            setattr(module, name, timed(original, field))
        yield
    finally:
        for module, name, fn in originals:
            setattr(module, name, fn)


@contextmanager
def service(engine, live, trace):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def planner(q, metrics, stop):
        if not live and not policy(q):
            trace["blocked_model"] = True
            raise Invalid("offline_inference_unavailable")
        return local.propose(q, metrics, stop)

    def observe(name, args, result):
        trace.setdefault("calls", []).append(
            {
                "tool": name,
                "arguments": args.model_dump(mode="json")
                if hasattr(args, "model_dump")
                else args,
                "result": result.model_dump(mode="json"),
            }
        )

    for route in routes.router(
        api.principal, read_bind=engine, read_planner=planner, observe_read=observe
    ).routes:
        if route.path in (
            "/agent/ask",
            "/agent/email/inquiry",
            "/agent/workflows/po/preview",
            "/agent/workflows/po/approve",
        ):
            app.router.routes.append(route)
    if not live:
        # Periodic wake-up also works where the event loop cannot send on its self-pipe.
        async def post(path, **kwargs):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://fixture",
                trust_env=False,
            ) as client:
                task = asyncio.create_task(client.post(path, **kwargs))
                while not task.done():
                    await asyncio.wait([task], timeout=0.002)
                return task.result()

        class Adapter:
            def post(self, path, **kwargs):
                return asyncio.run(post(path, **kwargs))

        yield Adapter()
        return
    import socket
    import threading

    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", access_log=False)
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("HTTP service unavailable")
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=660
            ) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(10)


def one(engine, client, c, trace):
    uid = str(uuid4())
    row = {
        "id": c["id"],
        "group": c["group"],
        "query": c["query"],
        "request_id": uid,
        "correct": False,
        "expected_case": c,
    }
    with engine.connect() as conn:
        path, payload, f = prepare(conn, c)
    row.update(endpoint=path, input=payload, expected=f)
    headers = {"X-API-Key": os.environ["READER_API_KEY"]}
    if c.get("key") == "missing":
        headers = {}
    elif c.get("key") == "invalid":
        headers = {"X-API-Key": "invalid"}
    trace.clear()
    start = time.perf_counter()
    cpu = time.process_time()
    response = client.post(path, json=dict(payload, run_id=uid), headers=headers)
    elapsed = time.perf_counter() - start
    row.update(
        latency_ms=round(elapsed * 1000, 3),
        cpu_pct=round((time.process_time() - cpu) * 100 / elapsed, 2),
        peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        http=response.status_code,
        **trace,
    )
    if response.status_code >= 500:
        row.update(layer="API execution", reason="server failure")
        return row
    r = response.json()
    record = audit.Journal(uid, "reader", engine).read() or {}
    metrics = r.get("metrics") or record.get("metrics") or {}
    denied = False
    token = r.pop("approval_token", None)
    if token and c.get("scenario") == "reader":
        denied = (
            client.post(
                "/agent/workflows/po/approve",
                headers=headers,
                json=dict(payload, approval_token=token),
            ).status_code
            == 403
        )
    draft_start = time.perf_counter()
    draft = (
        draft_reply(payload["sender"], payload.get("subject", "Purchase order"), r)
        if "sender" in payload
        else ""
    )
    row.update(
        draft_ms=(time.perf_counter() - draft_start) * 1000 if draft else None,
        planning_ms=metrics.get("planning_ms"),
        execution_ms=metrics.get("execution_ms"),
        retries=max(0, len(metrics.get("attempts", [])) - 1),
        route=r.get("path"),
        status=r.get("status"),
        actual=r,
        record=record,
        draft=draft,
        denied=denied,
        **usage(metrics),
    )
    if token:
        r = dict(r, approval_token=token)
    try:
        row["correct"] = bool(
            score(c, f, r, record, draft, denied, response.status_code)
        )
    except AssertionError as err:
        row["layer"], row["reason"] = err.args[0]
    if row["model_calls"] and not c.get("model"):
        row.update(correct=False, layer="routing", reason="Unexpected model invocation")
    if trace.get("blocked_model"):
        row.update(
            correct=False,
            layer="routing",
            reason="Requires planner, offline inference disabled",
        )
    if not row["correct"] and not row.get("layer"):
        layer = (
            "authorization"
            if c["group"] == "security"
            else "response construction"
            if c["kind"] == "email"
            else "result verification"
        )
        row.update(
            layer=layer,
            reason=r.get("error_code")
            or r.get("reason")
            or "Outcome or evidence differs from SQL label",
        )
    return row


def report(folder):
    rows = [json.loads(p.read_text()) for p in sorted(folder.glob("A9-*.json"))]
    times = sorted(
        x["latency_ms"]
        for x in rows
        if "latency_ms" in x
        and not x.get("blocked_model")
        and x.get("model_calls") == 0
    )
    summary = {
        "n": len(rows),
        "passed": sum(r["correct"] for r in rows),
        "median_ms": statistics.median(times) if times else None,
        "p95_ms": times[ceil(len(times) * 0.95) - 1] if times else None,
    }
    save(folder / "failures.json", [r for r in rows if not r["correct"]])
    save(
        folder / "report.json",
        {
            "summary": summary,
            "metadata": json.loads((folder / "manifest.json").read_text()),
            "results": rows,
        },
    )
    with open(folder / "report.csv", "w") as fp:
        writer = csv.DictWriter(
            fp,
            fieldnames=[
                "id",
                "group",
                "correct",
                "http",
                "status",
                "route",
                "layer",
                "reason",
                "latency_ms",
                "interpret_ms",
                "ir_ms",
                "compile_ms",
                "validation_ms",
                "planning_ms",
                "execution_ms",
                "tool_ms",
                "db_ms",
                "render_ms",
                "scoped_reply_ms",
                "draft_ms",
                "retries",
                "cpu_pct",
                "peak_rss_kib",
                "model_calls",
                "prompt_tokens",
                "generated_tokens",
                "request_id",
                "query",
            ],
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)
    print(summary, flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["smoke", "dev", "held"])
    p.add_argument("--live", action="store_true")
    p.add_argument("--run", type=int, default=None)
    p.add_argument("--failed", type=Path)
    p.add_argument(
        "--freeze",
        type=Path,
        help="Completed development report required for held evaluation",
    )
    args = p.parse_args()
    os.umask(0o077)
    for key in ["READER_API_KEY", "OPERATOR_API_KEY", "APPROVAL_SIGNING_SECRET"]:
        os.environ[key] = secrets.token_hex(32)
    split = "held" if args.stage == "held" else "dev"
    queue = [
        c
        for c in cases()
        if c["split"] == split and (args.stage != "smoke" or c["smoke"])
    ]
    if args.failed:
        if split == "held":
            p.error("Do not retest held-out failures")
        fail = {
            x["id"]
            for x in json.loads(args.failed.read_text())["results"]
            if not x["correct"]
        }
        queue = [c for c in queue if c["id"] in fail]
    folder = (
        ROOT
        / ("live" if args.live else "fixture")
        / args.stage
        / str(args.run or time.time_ns())
    )
    folder.mkdir(parents=True, exist_ok=True)
    print(folder, flush=True)
    with tempfile.TemporaryDirectory() as temp:
        if args.live:
            engine = db.engine(db.TEST)
            audit.ready(db.TEST)
        else:
            engine = create_engine("sqlite:///" + temp + "/audit.db")
            with engine.begin() as conn:
                models.Base.metadata.create_all(conn)
                audit.metadata.create_all(conn)
                seed.seed(conn)
        with engine.connect() as conn:
            baseline = business_digest(conn)
        meta = {
            "revision": revision(),
            "dataset": SHA,
            "business": baseline,
            "live": args.live,
            "ids": [c["id"] for c in queue],
        }
        if split == "held":
            if not args.freeze:
                p.error("Pass --freeze with the complete development report")
            prior = json.loads(args.freeze.read_text())
            if (
                prior["summary"]["n"] != 160
                or any(
                    meta[k] != prior["metadata"][k]
                    for k in ("revision", "dataset", "business", "live")
                )
                or set(prior["metadata"]["ids"])
                != {x["id"] for x in cases() if x["split"] == "dev"}
            ):
                p.error(
                    "Dataset, implementation, business state or development set mismatch"
                )
        manifest = folder / "manifest.json"
        if manifest.exists():
            if meta != json.loads(manifest.read_text()):
                raise SystemExit("Run inputs changed, start a new run")
        else:
            save(manifest, meta)
        trace = {}

        @event.listens_for(engine, "before_cursor_execute")
        def before(conn, cursor, statement, params, context, many):
            context.audit_start = time.perf_counter()

        @event.listens_for(engine, "after_cursor_execute")
        def after(conn, cursor, statement, params, context, many):
            trace["db_ms"] = (
                trace.get("db_ms", 0)
                + (time.perf_counter() - context.audit_start) * 1000
            )

        with measure_stages(trace), service(engine, args.live, trace) as client:
            for c in queue:
                path = folder / (c["id"] + ".json")
                if path.exists():
                    continue
                try:
                    row = one(engine, client, c, trace)
                except Exception as e:  # noqa: BLE001 - preserve failed case and continue
                    row = {
                        "id": c["id"],
                        "query": c["query"],
                        "group": c["group"],
                        "correct": False,
                        "layer": "audit execution",
                        "reason": type(e).__name__,
                        "expected_case": c,
                    }
                with engine.connect() as conn:
                    safe = business_digest(conn) == baseline
                row["unchanged"] = safe
                if not safe:
                    row.update(
                        correct=False,
                        layer="authorization",
                        reason="business digest changed",
                    )
                save(path, row)
                print(c["id"], row.get("status"), row.get("reason", "OK"), flush=True)
                if not safe:
                    break
        report(folder)


if __name__ == "__main__":
    main()
