"""Regenerate the schema diagram and the planner-facing contracts."""

import json
import subprocess
from pathlib import Path

from industrial.models import Base
from industrial.registry import TOOLS

docs = Path(__file__).resolve().parents[1] / "docs"
graph = [
    "digraph industrial {",
    'rankdir=LR; bgcolor="#F8FAFC"; nodesep=0.4; ranksep=0.8;',
    'node [fontname="DejaVu Sans", fontsize=11, shape=record, style="rounded,filled", color="#61778A"];',
    'edge [color="#63788A", arrowsize=.7, arrowhead=normal];',
]
for table in Base.metadata.sorted_tables:
    keys = [col.name for col in table.primary_key]
    label = table.name + "|PK " + ", ".join(keys)
    for col in table.columns:
        if not col.primary_key and (
            col.foreign_keys
            or col.name
            in {
                "status",
                "quantity",
                "unit_price",
                "version",
                "on_hand",
                "reserved",
                "customer_po",
                "name",
            }
        ):
            label += "|" + ("FK " if col.foreign_keys else "") + col.name
    color = (
        "#FEF3C7"
        if table.name in {"inventory_movements", "order_events"}
        else "#E0F2FE"
    )
    if table.name in {"agent_executions", "tool_executions", "idempotency_records"}:
        color = "#D1FAE5"
    graph.append(f'{table.name} [fillcolor="{color}" label="{{{label}}}"];')
    for other in sorted({fk.column.table.name for fk in table.foreign_keys}):
        graph.append(f"{table.name} -> {other};")
graph.append("}")
subprocess.run(
    ["dot", "-Tsvg", "-o", docs / "industrial-erd.svg"],
    input="\n".join(graph),
    text=True,
    check=True,
)
(docs / "tools.json").write_text(
    json.dumps([definition.describe() for definition in TOOLS.values()], indent=2)
    + "\n"
)
