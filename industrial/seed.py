"""Fixed synthetic development snapshot, generated in dependency order."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from random import Random

from sqlalchemy import func, select, text

from . import models as m
from .db import MAIN, TEST, engine, verify

ANCHOR = datetime(2026, 12, 21, 9, tzinfo=UTC)
DAY = timedelta(days=1)
CATEGORIES = [
    ("BRG", "Bearing", "deep groove ball bearing", 120),
    ("PMP", "Pump", "centrifugal process pump", 250000),
    ("MS", "Mechanical seal", "carbon ceramic seal kit", 2400),
    ("MTR", "Motor", "three phase induction motor", 65000),
    ("VLV", "Valve", "stainless isolation valve", 8500),
    ("SNS", "Sensor", "inductive proximity sensor", 2300),
    ("EL", "Electrical", "DIN rail contactor", 4500),
    ("CPL", "Coupling", "flexible shaft coupling", 3200),
    ("FLT", "Filter", "hydraulic return filter", 1700),
    ("BLT", "Belt", "reinforced timing belt", 950),
]
SPECIAL = [
    ("BEARING-6204", 0, "6204 open ball bearing"),
    ("BEARING-6204-ZZ", 0, "6204 double shielded ball bearing"),
    ("BEARING-6204-2RS", 0, "6204 double rubber sealed bearing"),
    ("IT-012-OP", 5, "Optical sensor 12 mm"),
    ("SH-565", 7, "Shaft coupling 565"),
    ("BFP-101", 1, "Boiler feed pump 101"),
]


def generate():
    rng = Random(6204)
    rows = {t.name: [] for t in m.Base.metadata.sorted_tables}

    def add(model, **values):
        values.setdefault("created_at", ANCHOR - 365 * DAY)
        rows[model.__tablename__].append(values)
        return values

    for i in range(100):
        region = [
            "Delta",
            "Summit",
            "Western",
            "Atlas",
            "River",
            "Cobalt",
            "Eastern",
            "Prime",
            "Apex",
            "Harbor",
        ][i // 10]
        sector = [
            "Steel",
            "Cement",
            "Power",
            "Paper",
            "Foundry",
            "Textiles",
            "Refining",
            "Machining",
            "Water",
            "Packaging",
        ][i % 10]
        add(
            m.Customer,
            code=f"C{i + 1:03}",
            name=f"{region} {sector} Works",
            email=f"orders{i + 1}@customer.example",
            active=True,
        )
    suppliers = {}
    for i in range(30):
        code = f"S{i + 1:03}"
        suppliers[code] = []
        add(
            m.Supplier,
            code=code,
            name=f"{['Nova', 'Vertex', 'Orion'][i // 10]} {CATEGORIES[i % 10][1]} Supply",
            email=f"sales{i + 1}@supplier.example",
            active=True,
        )
    warehouses = [m.DEFAULT_WAREHOUSE_CODE]
    add(m.Warehouse, code=m.DEFAULT_WAREHOUSE_CODE, name="Default Warehouse", active=True)
    parts = {}
    balances = {}
    for i in range(500):
        if i < len(SPECIAL):
            code, category, name = SPECIAL[i]
        else:
            category = i % 10
            prefix, _, description, _ = CATEGORIES[category]
            code = f"{prefix}-{1000 + i}"
            name = f"{description.title()} series {1000 + i}"
        _, label, _, base = CATEGORIES[category]
        supplier = f"S{category + 1 + 10 * ((i // 10) % 3):03}"
        suppliers[supplier].append(code)
        parts[code] = add(
            m.Part,
            code=code,
            name=name,
            category=label,
            supplier_code=supplier,
            unit_price=Decimal(rng.randint(base, 3 * base)) / 100,
            lead_days=rng.randint(3, 56),
            active=True,
        )
        for wh in warehouses:
            balances[wh, code] = add(
                m.Inventory,
                warehouse_code=wh,
                part_code=code,
                on_hand=0,
                reserved=0,
                updated_at=ANCHOR,
            )

    def move(wh, code, order, kind, hand, hold, when):
        add(
            m.Movement,
            id=f"M{len(rows['inventory_movements']) + 1:06}",
            warehouse_code=wh,
            part_code=code,
            order_id=order,
            tool_run_id=None,
            kind=kind,
            hand_delta=hand,
            reserved_delta=hold,
            created_at=when,
        )

    def event(order, purchase, v, kind, status, details, when):
        add(
            m.OrderEvent,
            id=f"E{len(rows['order_events']) + 1:06}",
            order_id=order,
            purchase_id=purchase,
            tool_run_id=None,
            version=v,
            kind=kind,
            status=status,
            details=details,
            created_at=when,
        )

    for i in range(1, 501):
        oid = f"SO-{i:04}"
        cust = f"C{rng.randint(1, 100):03}"
        wh = m.DEFAULT_WAREHOUSE_CODE
        state = (
            "fulfilled"
            if i <= 220
            else "partial"
            if i <= 280
            else "reserved"
            if i <= 400
            else "cancelled"
            if i <= 450
            else "open"
        )
        age = (
            rng.randint(45, 160)
            if state in {"fulfilled", "cancelled"}
            else rng.randint(4, 15)
        )
        placed = ANCHOR - age * DAY
        due = (placed + 21 * DAY).date()
        version = 2 if state in ("fulfilled", "partial", "cancelled") else 1
        change = placed + DAY * (12 if state == "fulfilled" else 3)
        message = f"seed-{i}@customer.example"
        add(
            m.IncomingEmail,
            message_id=message,
            customer_code=cust,
            sender=rows["customers"][int(cust[1:]) - 1]["email"],
            subject=f"Purchase request PO-{i:04}",
            body="Please supply the listed items.",
            attachments=[],
            status="accepted",
            created_at=placed,
        )
        add(
            m.SalesOrder,
            id=oid,
            customer_code=cust,
            customer_po=f"PO-{i:04}",
            warehouse_code=wh,
            message_id=message,
            requested_date=due,
            status=state,
            version=version,
            created_at=placed,
            updated_at=change if version > 1 else placed,
        )
        snapshot = {}
        eligible = [p for p in parts if (wh, p) != (wh, "BEARING-6204-2RS")]
        for k, part in enumerate(rng.sample(eligible, 4)):
            qty = rng.randint(
                1, 4 if parts[part]["category"] in ("Pump", "Motor") else 14
            )
            shipped = (
                qty if state == "fulfilled" or (state == "partial" and k < 2) else 0
            )
            held = qty - shipped if state in ("reserved", "partial") else 0
            price = parts[part]["unit_price"]
            snapshot[part] = {"quantity": str(qty), "unit_price": str(price)}
            add(
                m.SalesLine,
                order_id=oid,
                part_code=part,
                quantity=qty,
                shipped=shipped,
                unit_price=price,
                active=True,
                created_at=placed,
            )
            if state != "open":
                move(wh, part, oid, "created", 0, qty, placed)
                if shipped or state == "cancelled":
                    move(
                        wh,
                        part,
                        oid,
                        "shipped" if shipped else "cancelled",
                        -shipped,
                        -qty,
                        change,
                    )
                add(
                    m.Reservation,
                    order_id=oid,
                    part_code=part,
                    warehouse_code=wh,
                    quantity=held,
                    status="active" if held else "consumed" if shipped else "released",
                    created_at=placed,
                    updated_at=change if version > 1 else placed,
                )
                balances[wh, part]["reserved"] += held
        event(
            oid,
            None,
            1,
            "created",
            "open" if state == "open" else "reserved",
            {"lines": snapshot, "requested_date": str(due)},
            placed,
        )
        if version > 1:
            event(
                oid,
                None,
                2,
                state,
                state,
                {
                    "shipped": {
                        line["part_code"]: line["shipped"]
                        for line in rows["sales_order_lines"][-4:]
                    }
                },
                change,
            )
        if i <= 400:
            status = (
                "delivered"
                if state == "fulfilled"
                else ("delayed" if i % 3 == 0 else "in_transit")
                if state == "partial"
                else "planned"
            )
            add(
                m.Shipment,
                id=f"SHIP-{i:04}",
                order_id=oid,
                tracking_code=f"TRK-26-{i:07}",
                status=status,
                expected_date=due + 7 * DAY if status == "delayed" else due,
                delivered_date=change.date() if state == "fulfilled" else None,
                created_at=placed + DAY,
            )
    order_parts = {}
    for line in rows["sales_order_lines"]:
        order_parts.setdefault(line["order_id"], line["part_code"])
    for i in range(1, 181):
        if i <= 35:
            status = "completed"
        elif i <= 85:
            status = "in_progress"
        elif i <= 115:
            status = "on_hold"
        elif i <= 160:
            status = "planned"
        else:
            status = "cancelled"
        order_id = f"SO-{i:04}"
        part_code = order_parts[order_id]
        planned = Decimal(12 + (i * 7) % 80)
        if status == "completed":
            completed = planned
        elif status == "in_progress":
            completed = planned * Decimal(25 + i % 50) / Decimal(100)
        elif status == "on_hold":
            completed = planned * Decimal("0.4")
        elif status == "cancelled":
            completed = planned * Decimal("0.15")
        else:
            completed = Decimal(0)
        start_offset = 2 if status == "planned" else -14
        due_offset = (
            -4
            if status == "completed"
            else -3
            if status == "in_progress" and i <= 45
            else 8
            if status == "in_progress"
            else 4
            if status == "on_hold"
            else 20
            if status == "planned"
            else -1
        )
        add(
            m.ProductionOrder,
            id=f"PROD-{i:04}",
            sales_order_id=order_id,
            part_code=part_code,
            product=parts[part_code]["name"],
            planned_quantity=planned,
            completed_quantity=completed.quantize(Decimal("0.001")),
            start_date=(ANCHOR + start_offset * DAY).date(),
            expected_completion_date=(ANCHOR + due_offset * DAY).date(),
            status=status,
            created_at=ANCHOR - 10 * DAY,
        )
    shipped_totals = {}
    for row in rows["inventory_movements"]:
        key = (row["warehouse_code"], row["part_code"])
        shipped_totals[key] = shipped_totals.get(key, 0) - row["hand_delta"]
    for (wh, p), row in balances.items():
        spare = rng.randint(2, 15 if parts[p]["category"] in ("Pump", "Motor") else 200)
        if (wh, p) == (m.DEFAULT_WAREHOUSE_CODE, "BEARING-6204-2RS"):
            spare = 1
        row["on_hand"] = spare + row["reserved"]
        move(
            wh,
            p,
            None,
            "opening",
            row["on_hand"] + shipped_totals.get((wh, p), 0),
            0,
            ANCHOR - 300 * DAY,
        )
    for i in range(1, 301):
        pid = f"PO-{i:04}"
        supplier = f"S{1 + (i - 1) % 30:03}"
        status = ["pending", "amended", "received", "received", "cancelled"][i % 5]
        placed = ANCHOR - (90 if status in ("received", "cancelled") else 3) * DAY
        selected = rng.sample(suppliers[supplier], 3)
        due = placed.date() + max(parts[code]["lead_days"] for code in selected) * DAY
        amended = status == "amended"
        add(
            m.PurchaseOrder,
            id=pid,
            supplier_code=supplier,
            warehouse_code=m.DEFAULT_WAREHOUSE_CODE,
            status=status,
            version=2 if amended else 1,
            expected_date=due + 7 * DAY if amended else due,
            created_at=placed,
        )
        for p in selected:
            add(
                m.PurchaseLine,
                purchase_id=pid,
                part_code=p,
                supplier_code=supplier,
                quantity=rng.randint(5, 80),
                unit_price=(parts[p]["unit_price"] * Decimal(".72")).quantize(
                    Decimal(".01")
                ),
                created_at=placed,
            )
        event(
            None,
            pid,
            1,
            "created",
            "pending" if amended else status,
            {"expected_date": str(due)},
            placed,
        )
        if amended:
            event(
                None,
                pid,
                2,
                "amended",
                status,
                {"expected_date": str(due + 7 * DAY)},
                placed + DAY,
            )
    return rows


def seed(connection):
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(621471)"))
    if connection.scalar(select(m.Movement.id).where(m.Movement.id == "M000001")):
        return False
    tables = m.Base.metadata.sorted_tables
    if any(connection.scalar(select(func.count()).select_from(t)) for t in tables):
        raise RuntimeError("Refusing to mix fixtures into a populated database")
    rows = generate()
    for table in tables:
        if rows[table.name]:
            connection.execute(table.insert(), rows[table.name])
    return True


def main(database):
    with engine(database, migrate=True).begin() as conn:
        verify(conn, database, migrate=True)
        print("Seed inserted" if seed(conn) else "Existing seed preserved")
        for table in m.Base.metadata.sorted_tables:
            print(table.name, conn.scalar(select(func.count()).select_from(table)))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("database", choices=(MAIN, TEST))
    main(parser.parse_args().database)
