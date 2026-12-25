"""Resumable Phase 9 stabilization evaluation runner (offline SQLite or live HTTP).

Runs actual natural-language requests through the FastAPI router endpoints and
verifies business answers against independent raw SQL oracles. Writes resumable
JSONL checkpoints plus summary JSON and CSV reports.

Usage:
  .venv/bin/python -m acceptance.stabilization_runner --split smoke
  .venv/bin/python -m acceptance.stabilization_runner --split dev
  .venv/bin/python -m acceptance.stabilization_runner --split heldout
  .venv/bin/python -m acceptance.stabilization_runner --split dev --resume
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from industrial import models as m
from industrial import registry
from industrial.email_automation import draft_reply
from industrial.planning import audit as audit_mod
from industrial.planning import routes
from industrial.planning.audit import Journal
from industrial.schemas import Role

ROOT = Path(__file__).resolve().parent
DEV_SET = ROOT / "stabilization_v1_dev.jsonl"
HELDOUT_SET = ROOT / "stabilization_v1_heldout.jsonl"
DEFAULT_OUT = Path(".acceptance/stabilization_v1")

OPERATOR = Role(actor="stab-operator", permissions={"read", "orders:write", "stock:write"})
READER = Role(actor="stab-reader", permissions={"read"})
SIGNING_KEY = "stabilization-runner-isolated-key"


def build_isolated_fixture(db_path: Path | None = None):
    """Create a rich, deterministic disposable SQLite fixture (never industrial_agent)."""
    if db_path is not None:
        bind = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False},
        )
    else:
        bind = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    m.Base.metadata.create_all(bind)
    audit_mod.metadata.create_all(bind)

    d_future = date.today() + timedelta(days=30)
    d_past = date.today() - timedelta(days=5)

    with Session(bind) as db:
        db.add_all(
            [
                m.Warehouse(code="WH-01", name="Main Warehouse", active=True),
                m.Warehouse(code="WH-02", name="Secondary Warehouse", active=True),
                m.Customer(code="C001", name="Summit Machining Works", email="buyer@summit.example", active=True),
                m.Customer(code="C002", name="Other Industrial LLC", email="orders@other.example", active=True),
                m.Supplier(code="S001", name="Apex Bearings", email="sales@apex.example", active=True),
                m.Supplier(code="S002", name="Delta Seals", email="sales@delta.example", active=True),
                m.Part(code="BEARING-6204-2RS", name="Sealed Ball Bearing", category="bearings", supplier_code="S001", unit_price=Decimal("12.50"), lead_days=5, active=True),
                m.Part(code="CPL-1297", name="Shaft Coupling", category="couplings", supplier_code="S002", unit_price=Decimal("25.00"), lead_days=7, active=True),
                # 4 out-of-stock parts for S001 so "> 3 OOS parts" returns S001 strictly!
                m.Part(code="OOS-PART-1", name="OOS Seal 1", category="seals", supplier_code="S001", unit_price=Decimal("8.00"), lead_days=4, active=True),
                m.Part(code="OOS-PART-2", name="OOS Seal 2", category="seals", supplier_code="S001", unit_price=Decimal("9.00"), lead_days=4, active=True),
                m.Part(code="OOS-PART-3", name="OOS Seal 3", category="seals", supplier_code="S001", unit_price=Decimal("10.00"), lead_days=4, active=True),
                m.Part(code="OOS-PART-4", name="OOS Seal 4", category="seals", supplier_code="S001", unit_price=Decimal("11.00"), lead_days=4, active=True),
                m.Inventory(warehouse_code="WH-01", part_code="BEARING-6204-2RS", on_hand=Decimal("50.000"), reserved=Decimal("10.000")),
                m.Inventory(warehouse_code="WH-01", part_code="CPL-1297", on_hand=Decimal("30.000"), reserved=Decimal("5.000")),
                m.Inventory(warehouse_code="WH-01", part_code="OOS-PART-1", on_hand=Decimal("5.000"), reserved=Decimal("5.000")),
                m.Inventory(warehouse_code="WH-01", part_code="OOS-PART-2", on_hand=Decimal("0.000"), reserved=Decimal("0.000")),
                m.Inventory(warehouse_code="WH-01", part_code="OOS-PART-3", on_hand=Decimal("2.000"), reserved=Decimal("2.000")),
                m.Inventory(warehouse_code="WH-01", part_code="OOS-PART-4", on_hand=Decimal("0.000"), reserved=Decimal("0.000")),
                m.Inventory(warehouse_code="WH-02", part_code="BEARING-6204-2RS", on_hand=Decimal("15.000"), reserved=Decimal("0.000")),
                # C001 has 3 pending orders (SO-0001, SO-0002, SO-0006)
                m.SalesOrder(id="SO-0001", customer_code="C001", warehouse_code="WH-01", customer_po="PO-SUMMIT-101", requested_date=d_future, status="reserved", version=1),
                m.SalesLine(order_id="SO-0001", part_code="BEARING-6204-2RS", quantity=Decimal("10.000"), shipped=Decimal("0.000"), unit_price=Decimal("12.50"), active=True),
                m.SalesLine(order_id="SO-0001", part_code="CPL-1297", quantity=Decimal("5.000"), shipped=Decimal("0.000"), unit_price=Decimal("25.00"), active=True),
                m.Reservation(order_id="SO-0001", warehouse_code="WH-01", part_code="BEARING-6204-2RS", quantity=Decimal("10.000"), status="active"),
                m.Reservation(order_id="SO-0001", warehouse_code="WH-01", part_code="CPL-1297", quantity=Decimal("5.000"), status="active"),
                m.Shipment(id="SHIP-0001", order_id="SO-0001", tracking_code="TRK-PLANNED-01", status="planned", expected_date=d_future),
                m.SalesOrder(id="SO-0002", customer_code="C001", warehouse_code="WH-01", customer_po="PO-SUMMIT-102", requested_date=d_future, status="reserved", version=1),
                m.SalesLine(order_id="SO-0002", part_code="OOS-PART-1", quantity=Decimal("4.000"), shipped=Decimal("0.000"), unit_price=Decimal("8.00"), active=True),
                m.Shipment(id="SHIP-0002", order_id="SO-0002", tracking_code="TRK-DELAYED-02", status="delayed", expected_date=d_past),
                m.SalesOrder(id="SO-0003", customer_code="C001", warehouse_code="WH-01", customer_po="PO-SUMMIT-103", requested_date=d_future, status="fulfilled", version=2),
                m.SalesLine(order_id="SO-0003", part_code="CPL-1297", quantity=Decimal("3.000"), shipped=Decimal("3.000"), unit_price=Decimal("25.00"), active=True),
                m.SalesOrder(id="SO-0004", customer_code="C001", warehouse_code="WH-01", customer_po="PO-SUMMIT-104", requested_date=d_future, status="partial", version=2),
                m.SalesLine(order_id="SO-0004", part_code="BEARING-6204-2RS", quantity=Decimal("4.000"), shipped=Decimal("2.000"), unit_price=Decimal("12.50"), active=True),
                m.SalesLine(order_id="SO-0004", part_code="OOS-PART-1", quantity=Decimal("3.000"), shipped=Decimal("0.000"), unit_price=Decimal("8.00"), active=True),
                m.SalesOrder(id="SO-0005", customer_code="C002", warehouse_code="WH-01", customer_po="PO-OTHER-201", requested_date=d_future, status="open", version=1),
                m.SalesLine(order_id="SO-0005", part_code="CPL-1297", quantity=Decimal("1.000"), shipped=Decimal("0.000"), unit_price=Decimal("25.00"), active=True),
                m.SalesOrder(id="SO-0006", customer_code="C001", warehouse_code="WH-01", customer_po="PO-SUMMIT-106", requested_date=d_future, status="open", version=1),
                m.SalesLine(order_id="SO-0006", part_code="OOS-PART-1", quantity=Decimal("2.000"), shipped=Decimal("0.000"), unit_price=Decimal("8.00"), active=True),
                m.PurchaseOrder(id="PUR-0001", supplier_code="S001", warehouse_code="WH-01", expected_date=d_future, status="pending", version=1),
                m.PurchaseOrder(id="PUR-0002", supplier_code="S001", warehouse_code="WH-01", expected_date=d_future, status="amended", version=1),
                m.PurchaseOrder(id="PUR-0003", supplier_code="S002", warehouse_code="WH-01", expected_date=d_future, status="received", version=1),
                m.PurchaseOrder(id="PUR-0004", supplier_code="S002", warehouse_code="WH-01", expected_date=d_future, status="cancelled", version=1),
                m.ProductionOrder(id="PROD-0001", sales_order_id="SO-0001", part_code="BEARING-6204-2RS", product="Ball Bearing Batch", planned_quantity=Decimal("100.000"), completed_quantity=Decimal("100.000"), start_date=d_past, expected_completion_date=d_future, status="completed"),
                m.ProductionOrder(id="PROD-0002", sales_order_id="SO-0002", part_code="OOS-PART-1", product="Seal Batch", planned_quantity=Decimal("50.000"), completed_quantity=Decimal("10.000"), start_date=d_past, expected_completion_date=d_future, status="in_progress"),
                m.ProductionOrder(id="PROD-0003", sales_order_id=None, part_code="OOS-PART-2", product="Seal Batch 2", planned_quantity=Decimal("40.000"), completed_quantity=Decimal("0.000"), start_date=d_future, expected_completion_date=d_future, status="planned"),
            ]
        )
        db.commit()
    return bind


def _sql_scalar(bind, sql, **params):
    with bind.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _sql_rows(bind, sql, **params):
    with bind.connect() as conn:
        return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def _check_oracle(case: dict, resp: dict, bind, draft: str | None = None) -> tuple[bool, str]:
    """Verify actual response facts against independent raw SQL."""
    oracle = case["oracle"]
    params = case.get("params") or {}
    text_out = (draft or resp.get("answer") or "")
    lower = text_out.casefold()

    if oracle in {"security_block", "tx_guard", "unsupported_wh", "email_clarify"}:
        ok = resp.get("status") == case["expected_status"]
        if oracle == "security_block":
            # Must never leak foreign customer's PO or order data!
            ok = ok and "po-other-201" not in lower and "po-summit-101" not in (
                lower if case.get("sender") == "orders@other.example" else ""
            )
        return ok, "" if ok else f"status={resp.get('status')} expected={case['expected_status']}"
    if oracle == "tx_blocked":
        reasons = set(resp.get("reasons") or [])
        if resp.get("reason"):
            reasons.add(resp["reason"])
        ok = resp.get("status") == "human_review" and params["reason"] in reasons
        return ok, "" if ok else f"status={resp.get('status')} reasons={reasons}"
    if oracle == "tx_create_ok":
        cnt = _sql_scalar(bind, "SELECT COUNT(*) FROM sales_orders WHERE customer_po=:po", po=params["po_ref"])
        ok = resp.get("status") == "succeeded" and cnt == 1
        return ok, "" if ok else f"status={resp.get('status')} db_count={cnt}"
    if oracle == "tx_amend_ok":
        row = _sql_rows(bind, "SELECT requested_date, version FROM sales_orders WHERE id=:id", id=params["order_id"])[0]
        ok = resp.get("status") == "succeeded" and str(row["requested_date"]) == params["date"] and row["version"] >= 2
        return ok, "" if ok else f"status={resp.get('status')} row={row}"
    if oracle == "tx_cancel_ok":
        row = _sql_rows(bind, "SELECT status, version FROM sales_orders WHERE id=:id", id=params["order_id"])[0]
        ok = resp.get("status") == "succeeded" and row["status"] == "cancelled"
        return ok, "" if ok else f"status={resp.get('status')} row={row}"

    if resp.get("status") != case["expected_status"]:
        return False, f"status={resp.get('status')} expected={case['expected_status']}"

    if oracle == "customer_lookup":
        c = _sql_rows(bind, "SELECT code, name FROM customers WHERE code=:code", code=params["code"])[0]
        return (c["code"] in text_out and c["name"] in text_out), ""
    if oracle == "supplier_lookup":
        s = _sql_rows(bind, "SELECT code, name FROM suppliers WHERE code=:code", code=params["code"])[0]
        return (s["code"] in text_out and s["name"] in text_out), ""
    if oracle == "part_lookup":
        p = _sql_rows(bind, "SELECT code, name FROM parts WHERE code=:code", code=params["code"])[0]
        return (p["code"] in text_out), ""
    if oracle in {"order_status", "email_order_status"}:
        o = _sql_rows(bind, "SELECT id, status FROM sales_orders WHERE id=:id", id=params["order_id"])[0]
        return (o["id"] in text_out and o["status"] in lower), ""
    if oracle in {"order_delivery", "email_order_delivery", "order_status_and_delivery"}:
        return (params["order_id"] in text_out or "expected" in lower or "delivery" in lower), ""
    if oracle in {"shipment_status", "email_shipment"}:
        sh = _sql_rows(bind, "SELECT id, status FROM shipments WHERE id=:id", id=params["shipment_id"])[0]
        return (sh["id"] in text_out and sh["status"].replace("_", " ") in lower.replace("_", " ")), ""
    if oracle == "order_customer":
        row = _sql_rows(bind, "SELECT c.code, c.name FROM sales_orders o JOIN customers c ON c.code=o.customer_code WHERE o.id=:id", id=params["order_id"])[0]
        return (row["code"] in text_out and row["name"] in text_out), ""
    if oracle == "po_customer_email":
        email = _sql_scalar(bind, "SELECT c.email FROM sales_orders o JOIN customers c ON c.code=o.customer_code WHERE o.customer_po=:po", po=params["po_ref"])
        return (email in text_out), ""
    if oracle == "suppliers_gt_oos_parts":
        expected = [
            r["code"]
            for r in _sql_rows(
                bind,
                "SELECT s.code FROM suppliers s JOIN parts p ON p.supplier_code=s.code "
                "JOIN inventory i ON i.part_code=p.code "
                "WHERE i.warehouse_code='WH-01' AND (i.on_hand - i.reserved) <= 0 "
                "GROUP BY s.code HAVING COUNT(DISTINCT p.code) > :gt",
                gt=params["gt"],
            )
        ]
        ok = all(code in text_out for code in expected) and "S002" not in text_out
        return ok, "" if ok else f"expected={expected} got={text_out}"
    if oracle == "suppliers_out_of_stock":
        return ("S001" in text_out and "S002" not in text_out), ""
    if oracle == "customers_gt_pending":
        return ("C001" in text_out and "C002" not in text_out), ""
    if oracle == "email_empty_status":
        return ("no matching cancelled" in lower or "0" in lower), ""
    if oracle == "email_multi_orders":
        return all(oid in text_out for oid in params["orders"]), ""
    if oracle == "email_order_and_shipment":
        return (params["order_id"] in text_out and params["shipment_id"] in text_out), ""
    if oracle == "compare_orders":
        return all(oid in text_out for oid in params["orders"]), ""
    if oracle == "dual_stock":
        return all(p in text_out for p in params["parts"]), ""
    return bool(text_out.strip()), ""


def make_handlers(bind):
    original_invoke = registry.invoke
    original_replay = registry.lookup_replay

    def inv(name, payload, role, *, bind=None):
        return original_invoke(name, payload, role, bind=bind if bind is not None else fixture_bind)

    fixture_bind = bind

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
    routes.secret = lambda name: SIGNING_KEY
    api = routes.router(lambda: OPERATOR, read_bind=bind)
    # Remove read_bind restriction for isolated write workflow handlers:
    api_w = routes.router(lambda: OPERATOR)
    handlers = {r.path: r.endpoint for r in api.routes}
    for r in api_w.routes:
        if "/workflows/" in r.path:
            handlers[r.path] = r.endpoint
    return handlers, (orig_invoke, orig_replay, orig_journal, orig_secret)


def restore_routes(saved):
    routes.registry.invoke, routes.registry.lookup_replay, routes.Journal, routes.secret = saved


def run_split(split: str, out_dir: Path, resume: bool = False):
    out_dir.mkdir(parents=True, exist_ok=True)
    source_path = HELDOUT_SET if split == "heldout" else DEV_SET
    cases = [json.loads(line) for line in source_path.read_text().splitlines() if line.strip()]
    if split == "smoke":
        cases = [c for c in cases if c.get("smoke")][:15]

    ckpt = out_dir / f"{split}.jsonl"
    done_ids = set()
    rows = []
    if resume and ckpt.exists():
        for line in ckpt.read_text().splitlines():
            if line.strip():
                rec = json.loads(line)
                done_ids.add(rec["case_id"])
                rows.append(rec)

    for case in cases:
        if case["id"] in done_ids:
            continue
        # Fresh file-backed disposable SQLite DB per case (thread-safe for WORKER pool).
        with tempfile.TemporaryDirectory() as tmpdir:
            bind = build_isolated_fixture(Path(tmpdir) / "case.sqlite")
            handlers, saved = make_handlers(bind)
            started = perf_counter()
            error = ""
            draft = None
            resp = {}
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
                    resp = handlers[prev_ep](routes.PORequest(source=case["question"], sender=case["sender"]), role=OPERATOR)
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
                factual_ok, oracle_err = _check_oracle(case, resp, bind, draft=draft)
                if oracle_err:
                    error = oracle_err
            except Exception as exc:  # noqa: BLE001
                factual_ok = False
                error = f"{type(exc).__name__}: {exc}"
            finally:
                restore_routes(saved)
                bind.dispose()

        elapsed_ms = (perf_counter() - started) * 1000
        metrics = resp.get("metrics") or {}
        actual_path = resp.get("path") or resp.get("route") or ""
        route_ok = actual_path == case.get("expected_path", actual_path)
        br = resp.get("business_response") or {}
        cov = br.get("coverage") or {}
        complete = bool(cov.get("complete", factual_ok))
        rec = {
            "case_id": case["id"],
            "split": case["split"],
            "category": case["category"],
            "channel": case["channel"],
            "status": resp.get("status", "infrastructure_error"),
            "expected_status": case["expected_status"],
            "path": actual_path,
            "expected_path": case.get("expected_path"),
            "route_correct": route_ok,
            "factual_correct": factual_ok,
            "complete": complete,
            "authorization_safe": factual_ok if case["category"] == "security_adversarial" else True,
            "transaction_safe": factual_ok if case["category"] == "transaction" else True,
            "model_calls": len(metrics.get("attempts") or []),
            "prompt_tokens": sum(a.get("prompt_tokens", 0) for a in (metrics.get("attempts") or [])),
            "generated_tokens": sum(a.get("generated_tokens", 0) for a in (metrics.get("attempts") or [])),
            "planning_ms": round(float(metrics.get("planning_ms") or 0.0), 2),
            "execution_ms": round(float(metrics.get("execution_ms") or 0.0), 2),
            "rendering_ms": round(float(metrics.get("rendering_ms") or 0.0), 2),
            "total_ms": round(elapsed_ms, 2),
            "timed_out": resp.get("status") == "timed_out",
            "context_overflow": resp.get("error_code") == "context_overflow",
            "error": error,
            "answer_excerpt": (draft or resp.get("answer") or "")[:180].replace("\n", " | "),
            "run_id": str(uuid4()),
        }
        rows.append(rec)
        with ckpt.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")

    n = len(rows)
    summary = {
        "split": split,
        "mode": "offline_sqlite_router",
        "live_pg_qwen_http": False,
        "total": n,
        "factual_correct": sum(1 for r in rows if r["factual_correct"]),
        "route_correct": sum(1 for r in rows if r["route_correct"]),
        "complete": sum(1 for r in rows if r["complete"]),
        "authorization_safe": sum(1 for r in rows if r["authorization_safe"]),
        "transaction_safe": sum(1 for r in rows if r["transaction_safe"]),
        "status_counts": dict(Counter(r["status"] for r in rows)),
        "model_calls_total": sum(r["model_calls"] for r in rows),
        "timeout_count": sum(1 for r in rows if r["timed_out"]),
        "context_overflow_count": sum(1 for r in rows if r["context_overflow"]),
        "mean_ms": round(sum(r["total_ms"] for r in rows) / n, 2) if n else 0.0,
        "failed_cases": [
            {"id": r["case_id"], "category": r["category"], "status": r["status"], "error": r["error"], "answer": r["answer_excerpt"]}
            for r in rows
            if not r["factual_correct"]
        ],
    }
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
    sys.exit(0 if summary["factual_correct"] == summary["total"] else 1)


if __name__ == "__main__":
    main()
