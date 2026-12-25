"""WSL smoke checks against the running local API. Print no credentials or records."""

import httpx

from industrial.db import secret

CHECKS = (
    ("tell me the understock items", "clarify", "missing_minimum", ()),
    ("Which items require replenishment?", "clarify", "missing_replenishment", ()),
    ("Show overdue sales orders", "unsupported", "missing_overdue_rule", ()),
    (
        "Show stockouts",
        "direct",
        None,
        ({"entity": "inventory", "out_of_stock": True},),
    ),
    (
        "Show low stock with available quantity below 8.25",
        "direct",
        None,
        (
            {
                "entity": "inventory",
                "quantity_field": "available",
                "quantity_operator": "lt",
                "quantity_value": "8.25",
            },
        ),
    ),
    (
        "List pending orders and stockouts",
        "direct",
        None,
        (
            {"entity": "orders", "status": "pending"},
            {"entity": "inventory", "out_of_stock": True},
        ),
    ),
)


def main():
    key = secret("READER_API_KEY")
    if not key:
        raise SystemExit(
            "Configure READER_API_KEY in the existing private WSL environment."
        )
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        trust_env=False,
        headers={"X-API-Key": key},
        timeout=30,
    ) as client:
        for question, path, reason, filters in CHECKS:
            result = (
                client.post("/agent/ask", json={"question": question})
                .raise_for_status()
                .json()
            )
            evidence = list(result.get("evidence", {}).values())
            if result["path"] != path or result["status"] != (
                "succeeded" if filters else path
            ):
                raise SystemExit(f"Unexpected result for {question!r}")
            if reason and result.get("route_reason") != reason:
                raise SystemExit(f"Unexpected route reason for {question!r}")
            if len(evidence) != len(filters) or result.get("metrics", {}).get(
                "attempts"
            ):
                raise SystemExit(f"Unexpected execution for {question!r}")
            for expected in filters:
                if not any(
                    row["tool"] == "list_business_records"
                    and expected.items() <= row["arguments"].items()
                    and not row.get("partial")
                    for row in evidence
                ):
                    raise SystemExit(f"Missing validated filter for {question!r}")
            print(f"{question!r} -> {path}, {len(evidence)} evidence records")
            if reason:
                print(result["answer"])


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        raise SystemExit(f"Local API check failed ({type(exc).__name__})") from None
