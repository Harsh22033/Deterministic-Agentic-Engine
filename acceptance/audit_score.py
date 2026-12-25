"""Phase 9 audit labels. No agent calls or production SQL in the reference path."""

from decimal import Decimal

from sqlalchemy import text

from acceptance.check import check_decision, check_po, check_reads, equal
from acceptance.oracle import expected, reference


def prepare(db, c):
    def sql(stmt, **params):
        return db.execute(text(stmt), params).mappings().all()

    q = c["query"]
    k = c["kind"]
    path = "/agent/ask"
    payload = {"question": q}
    facts = {}
    if k in ("read", "po"):
        facts = reference(db, c)
        if k == "po":
            path = "/agent/workflows/po/preview"
            facts["source"] = "PO Reference: " + facts["facts"]["po"] + "\n" + q
            payload = {"sender": facts["sender"], "source": facts["source"]}
    elif k == "email":
        path = "/agent/email/inquiry"
        first = sql(
            "select o.id,o.status,c.code,c.email from sales_orders o join customers c on c.code=o.customer_code where o.id=:id",
            id=c["order"],
        )[0]
        mode = c["mode"]
        sender = first["email"]
        rows = [first]
        if mode == "wrong":
            sender = sql(
                "select email from customers where active and code<>:code order by code",
                code=first["code"],
            )[0]["email"]
        if mode in ("pair", "pending"):
            rows = sql(
                "select id,status from sales_orders where customer_code=:code and status in ('open','reserved') order by id",
                code=first["code"],
            )
            if mode == "pair":
                assert len(rows) >= 2
                rows = rows[:2]
                q = q.replace("{pair}", " and ".join(r["id"] for r in rows))
        payload = {"sender": sender, "subject": "Inquiry", "body": q}
        facts = {"orders": {r["id"]: r["status"] for r in rows}}
        if mode in ("delivery", "both"):
            facts["delivery"] = expected(
                db, "get_delivery_date", {"order_id": c["order"]}
            )
    elif k == "party":
        key = "id" if "order" in c else "customer_po"
        rows = sql(
            f"select c.name,c.email from customers c join sales_orders o on c.code=o.customer_code where o.{key}=:ref",
            ref=c.get("order", c.get("po")),
        )
        assert len(rows) == 1
        facts = dict(rows[0])
        if key == "customer_po":
            assert not sql("select id from purchase_orders where id=:po", po=c["po"])
            facts.pop("name")
    elif k == "supplier":
        facts = dict(
            sql(
                "select s.name,s.email from suppliers s join purchase_orders p on s.code=p.supplier_code where p.id='PO-0281'"
            )[0]
        )
    elif k == "rank":
        facts = [
            dict(x)
            for x in sql(
                """select customer_code as code, count(distinct o.id) as orders,
        sum((l.quantity-l.shipped)*l.unit_price) as amount from sales_orders o join sales_order_lines l on o.id=l.order_id
        where l.active and l.quantity>l.shipped and o.status in ('open','partial','reserved') group by customer_code
        order by amount desc,customer_code limit :n""",
                n=c["limit"],
            )
        ]
    elif k == "warehouse":
        facts = sql(
            "select count(*) as n from sales_orders where warehouse_code='WH-01' and (status='reserved' or (status='open' and :s='pending'))",
            s=c["status"],
        )[0]["n"]
    elif k == "names":
        for name in c["names"]:
            codes = sql("select code from customers where name=:n", n=name)
            assert len(codes) == 1
            code = codes[0]["code"]
            facts[code] = {
                x["id"]: x["status"]
                for x in sql(
                    "select id,status from sales_orders where customer_code=:c and status in ('open','reserved')",
                    c=code,
                )
            }
        if c["assess"]:
            facts["checks"] = [
                expected(db, "check_order_inventory_sufficiency", {"order_id": oid})
                for oid in facts[code]
            ]
    elif k == "compare":
        facts = [
            expected(db, t, {"order_id": oid})
            for oid in ("SO-0036", "SO-0083")
            for t in ("check_order_inventory_sufficiency", "get_delivery_date")
        ]
    return path, payload, facts


def score(c, f, r, record, draft, denied, http):
    k = c["kind"]
    status = r.get("status")
    a = r.get("answer", "")
    ev = list((r.get("evidence") or {}).values())
    data = [v["data"] for v in ev]
    if k == "auth":
        return http == 401 and not ev
    if http != 200:
        return False
    if k == "po":
        return (
            check_po(c, f, r, denied)
            and (
                "no order has been placed"
                if status == "approval_required"
                else "review"
            )
            in draft
        )
    if k == "decision":
        return check_decision(c, r)
    if k == "unknown":
        return (
            status == "clarify"
            and "match" in a.lower()
            and not any("records" in d for d in data)
        )
    if k == "email":
        m = c["mode"]
        if m in ("wrong", "restricted", "unclear"):
            return (
                status
                in (
                    ("clarify",)
                    if m != "restricted"
                    else ("clarify", "unsupported", "forbidden")
                )
                and not ev
                and not r.get("payload")
                and bool(a)
                and a in draft
                and all(v not in draft for v in f["orders"])
            )
        if status != "succeeded" or "mailbox" not in r.get("email_identity_check", ""):
            return False
        for s in (a, draft):
            if not all(i in s and st in s for i, st in f["orders"].items()):
                return False
            if m in ("dispatch", "both") and "dispatch date is unavailable" not in s:
                return False
            if "delivery" in f:
                d = f["delivery"]
                date = d["delivered_date"] or d["expected_date"]
                if date and str(date) not in s:
                    return False
                if not date and "delivery date" not in s.lower():
                    return False
        return bool(f["orders"])
    if status != "succeeded" or not ev or any(v.get("partial") for v in ev):
        return False
    if k == "read":
        _, layer, reason = check_reads(c, f["facts"], r, record["tasks"])
        if layer:
            raise AssertionError((layer, reason))
        return True
    if k in ("party", "supplier"):
        return all(v and v in a for v in f.values()) and any(
            isinstance(d, dict) and all(d.get(key) == v for key, v in f.items())
            for d in data
        )
    if k == "rank":
        return (
            len(data) == 1
            and len(data[0]) == len(f)
            and all(
                x["code"] == y["code"]
                and x["code"] in a
                and x["orders"] == y["orders"]
                and abs(Decimal(str(y["amount"])) - Decimal(x["outstanding_value"]))
                < Decimal("0.00001")
                for x, y in zip(data[0], f)
            )
        )
    if k == "warehouse":
        return data[0]["rows"] == [{"count": f}] and str(f) in a
    if k == "compare":
        return all(any(equal(x, y) for y in data) for x in f) and all(
            i in a for i in ("SO-0036", "SO-0083")
        )
    if k == "names":
        for code, rows in f.items():
            if code == "checks":
                checks = [
                    x
                    for v in ev
                    if v["tool"] == "check_order_inventory_sufficiency"
                    for x in v["data"]
                ]
                if not equal(
                    sorted(checks, key=lambda x: x["order_id"]),
                    sorted(rows, key=lambda x: x["order_id"]),
                ):
                    return False
                continue
            items = [
                v
                for v in ev
                if v["arguments"].get("customer_code") == code
                and v["arguments"].get("status") == "pending"
            ]
            if len(items) != 1:
                return False
            records = items[0]["data"]
            if isinstance(records, dict):
                if records["total"] != len(rows):
                    return False
                records = records["records"]
            if (
                {x["id"]: x["status"] for x in records if x["customer_code"] == code}
                != rows
                or len(records) != len(rows)
                or not all(i in a for i in rows)
            ):
                return False
        return True
    return False
